"""SCOPES_GIT_HOST_SHARE: a share of SCOPES_GIT_MAX_ZOMBIES for each source host's git ops.

The scope git ops of one source host that stops answering may take only a
share of SCOPES_GIT_MAX_ZOMBIES.

Once that many of a host's ops are past their timeout and still running, or
that many of them timed out in a row, the host gets one op at a time: a new op
of its sources is refused while another is in flight, and the first op that
finishes within its timeout lifts this. A host whose ops answer is never
refused, so sources that all live on one host sync as before.

The live SCOPES_GIT_MAX_WORKERS slots keep a reserve for other hosts: once a
worker has seen ops of more than one host, one host's ops hold all but a tenth
of the slots (at least one stays free), and its further ops wait while other
hosts' ops take the rest. A sync pass keeps the same reserve in the slots of
its scopes.
"""

import asyncio
import threading
import weakref
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Generator,
    Iterable,
    Iterator,
)
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Never, cast

import opal_server.git_fetcher as git_fetcher_module
import pytest
import pytest_asyncio
from fastapi_websocket_pubsub import PubSubEndpoint
from opal_common.monitoring import metrics
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import capture_records
from opal_common.tests.loop_clock import LoopClock
from opal_server import git_cli
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.git_cli import OnGone
from opal_server.git_fetcher import (
    GitConcurrencyLimitExceededError,
    GitHostShareExceededError,
    GitPolicyFetcher,
    _get_live_ops_semaphore,
    _reset_git_executor_after_fork,
    drain_git_ops,
    git_op_in_flight,
    run_git_cli_op,
    shutdown_git_executor,
)
from opal_server.scopes import source_url
from opal_server.scopes.scope_repository import ScopeRepository
from opal_server.scopes.service import ScopesService
from opal_server.scopes.source_url import source_host
from opal_server.tests.scope_fakes import NullPubSub

_HOST = "stuck.example.test"
_OTHER = "fine.example.test"
# A timeout that runs out only when the test moves the loop's clock (LoopClock).
_AN_HOUR = 3600.0
# The timeout of an op whose stand-in moves the loop's clock past it itself (_run_past).
_SHORT = 0.05
# What an op tells its on_gone: whether its git succeeded.
_SUCCEEDED = True
_FAILED = False


@pytest.fixture(autouse=True)
def _share(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A share of 2 ops: SCOPES_GIT_MAX_ZOMBIES 4, the default share 0.5."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_ZOMBIES", 4)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_WORKERS", 10)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_HOST_SHARE", 0.5)
    shutdown_git_executor()
    yield
    shutdown_git_executor()


@pytest.fixture
def releases() -> Iterator[list[_Release]]:
    """What ends each hung op of a test (_hang), all set when it ends."""
    hung: list[_Release] = []
    yield hung
    for release in hung:
        release.set()


@pytest.fixture
def refusals(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    counted: list[dict[str, str]] = []

    def _increment(metric: str, tags: dict[str, str] | None = None) -> None:
        if metric == "opal_server.scopes.git_ops_refused":
            counted.append(dict(tags or {}))

    monkeypatch.setattr(metrics, "increment", _increment)
    return counted


_keys = iter(range(1_000_000))


class _Release:
    """What ends an op of _hang, at ``set``.

    At ``set`` its git, which outlived the op's stop, exits, and the op leaves flight.
    """

    def __init__(self) -> None:
        self.on_gone: OnGone | None = None

    def set(self) -> None:
        on_gone, self.on_gone = self.on_gone, None
        if on_gone is not None:
            on_gone(_FAILED)


def _loop_clock() -> LoopClock:
    """The LoopClock the running loop's time is read from; a new one if it has none yet."""
    clock = getattr(asyncio.get_running_loop().time, "__self__", None)
    return clock if isinstance(clock, LoopClock) else LoopClock()


async def _run_past(limit: float, *, moved_on_here: bool) -> None:
    """Sleep until just past ``limit`` seconds on the loop's clock.

    With ``moved_on_here`` the clock moves on by as much at once, after the
    sleep is armed, so no real time goes by; else the test moves it.
    """
    seconds = limit + 0.02
    if moved_on_here:
        asyncio.get_running_loop().call_soon(_loop_clock().advance, seconds)
    await asyncio.sleep(seconds)


async def _hang(
    releases: list[_Release], host: str = _HOST, op_timeout: float | None = None
) -> tuple[_Release, str]:
    """Run an op of ``host`` past its timeout, kept in flight by its git until released.

    One git command-line op of ``host`` that runs past its timeout (``op_timeout``, which
    the test runs out; by default _SHORT, which the op runs out itself) and
    raises it, as cli_fetch does once it has stopped git, while its git, which
    outlived the stop, keeps it in flight until released (at the latest when
    the test ends); what releases it, and its busy key.
    """
    release = _Release()
    releases.append(release)
    key = f"hung-{next(_keys)}"
    timeout = _SHORT if op_timeout is None else op_timeout

    async def _op(*, on_gone: OnGone, on_started: Callable[[], None]) -> Never:
        on_started()
        await _run_past(timeout, moved_on_here=op_timeout is None)
        release.on_gone = on_gone
        msg = f"git ran past its timeout of {timeout}s"
        raise git_cli.GitCliTimeoutError(msg)

    with pytest.raises(TimeoutError):
        await run_git_cli_op(_op, timeout=timeout, busy_key=key, hosts=(host,))
    return release, key


async def _hang_and_return(releases: list[_Release]) -> None:
    """An op of the host that times out, then returns."""
    release, key = await _hang(releases)
    release.set()
    await _wait_until(lambda: not git_op_in_flight(key))


async def _together(n: int, host: str = _HOST) -> None:
    """``n`` ops of ``host`` in flight at once, then answering; raises the refusal of one."""
    answer = asyncio.Event()

    async def _op(*, on_gone: OnGone, on_started: Callable[[], None]) -> None:
        on_started()
        await answer.wait()
        on_gone(_SUCCEEDED)

    ops = [
        asyncio.ensure_future(
            run_git_cli_op(
                _op,
                timeout=_AN_HOUR,
                busy_key=f"together-{next(_keys)}",
                hosts=(host,),
            )
        )
        for _ in range(n)
    ]
    await _settle()
    answer.set()
    await asyncio.gather(*ops)


async def _answer(host: str = _HOST) -> None:
    """An op of ``host`` that answers at once; raises its refusal."""
    await _seen(host)


async def _wait_until(predicate: Callable[[], object], seconds: float = 30.0) -> None:
    for _ in range(int(seconds / 0.01)):
        if predicate():
            return
        await asyncio.sleep(0.01)
    msg = "condition not reached"
    raise AssertionError(msg)


def test_the_default_share_is_half() -> None:
    assert OpalServerConfig(prefix="OPAL_").SCOPES_GIT_HOST_SHARE == 0.5


@pytest.mark.asyncio
async def test_a_host_whose_ops_hang_is_refused_at_its_share(
    releases: list[_Release], refusals: list[dict[str, str]]
) -> None:
    await _hang(releases)
    await _hang(releases)

    with pytest.raises(GitHostShareExceededError) as refused:
        await _answer()

    assert isinstance(refused.value, GitConcurrencyLimitExceededError)
    assert _HOST in str(refused.value)
    assert "SCOPES_GIT_HOST_SHARE" in str(refused.value)
    assert refusals == [{"pid": refusals[0]["pid"], "reason": "host_share"}]


@pytest.mark.asyncio
async def test_other_hosts_and_hostless_ops_keep_running(releases: list[_Release]) -> None:
    await _hang(releases)
    await _hang(releases)

    await _answer(host=_OTHER)
    await _seen()


@pytest.mark.asyncio
async def test_below_its_share_a_host_is_not_limited(releases: list[_Release]) -> None:
    await _hang(releases)

    await _answer()


@pytest.mark.asyncio
async def test_a_host_whose_ops_answer_is_never_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Twelve ops of the host at once, past its share and the git slots.

    Each counts toward SCOPES_GIT_MAX_ZOMBIES while in flight, so the ceiling is raised here, with
    the share kept at 2.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_ZOMBIES", 40)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_HOST_SHARE", 0.05)
    await _together(12)


@pytest.mark.asyncio
async def test_the_refusal_ends_once_the_hung_ops_return(releases: list[_Release]) -> None:
    first, first_key = await _hang(releases)
    second, second_key = await _hang(releases)
    with pytest.raises(GitHostShareExceededError):
        await _answer()

    first.set()
    second.set()
    await _wait_until(lambda: not git_op_in_flight(first_key) and not git_op_in_flight(second_key))

    await _answer()
    await _together(3)


@pytest.mark.asyncio
async def test_answers_between_timeouts_keep_the_host_unlimited(releases: list[_Release]) -> None:
    for _ in range(3):
        await _hang_and_return(releases)
        await _answer()

    await _together(3)


@pytest.mark.asyncio
async def test_an_op_admitted_before_the_host_was_limited_is_refused_at_its_slot(
    releases: list[_Release], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An op that waited for a slot while its host reached its share is refused at the slot.

    An op that waited for a git slot while its host reached its share is
    refused once it gets the slot, instead of adding to the host's hung ops.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_WORKERS", 1)
    shutdown_git_executor()
    clock = LoopClock()
    await _hang(releases)
    holder = asyncio.ensure_future(_hang(releases, op_timeout=_AN_HOUR))
    await _settle()
    waiting = asyncio.ensure_future(_answer())
    await _settle()
    assert not waiting.done()

    clock.advance(2 * _AN_HOUR)
    await holder  # timed out: _hang checks it
    with pytest.raises(GitHostShareExceededError):
        await waiting


@pytest.mark.asyncio
async def test_the_refusal_is_logged_once_per_episode(releases: list[_Release]) -> None:
    await _hang(releases)
    await _hang(releases)

    with capture_records() as logs:
        for _ in range(3):
            with pytest.raises(GitHostShareExceededError):
                await _answer()

    errors = [r["message"] for r in logs.emitted if r["level"].name == "ERROR"]
    assert len(errors) == 1, errors
    assert _HOST in errors[0]
    assert "SCOPES_GIT_HOST_SHARE" in errors[0]


@pytest.mark.parametrize("share", [1.0, 2.0, 0.0, -0.5, float("nan"), float("inf")])
@pytest.mark.asyncio
async def test_a_share_outside_zero_to_one_sets_no_limit(
    share: float, releases: list[_Release], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_HOST_SHARE", share)
    for _ in range(3):
        await _hang(releases)

    await _answer()


@pytest.mark.parametrize("ceiling", [0, -1])
@pytest.mark.asyncio
async def test_no_ceiling_means_no_limit_per_host(
    ceiling: int, releases: list[_Release], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_ZOMBIES", ceiling)
    for _ in range(3):
        await _hang(releases)

    await _answer()


@pytest.mark.asyncio
async def test_the_share_rounds_up(
    releases: list[_Release], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_ZOMBIES", 5)
    await _hang(releases)
    await _hang(releases)
    await _answer()  # ceil(0.5 * 5) = 3

    await _hang(releases)
    with pytest.raises(GitHostShareExceededError):
        await _answer()


def _cli_op(*, hang: bool, timeout: float, moved_on_here: bool) -> Callable[..., Awaitable[None]]:
    """A git command-line op that, like cli_fetch, stops itself at its timeout.

    Or, when it does not hang, one that answers at once. With ``moved_on_here``
    it runs out its timeout itself (_run_past).
    """

    async def _op(*, on_gone: OnGone, on_started: Callable[[], None]) -> None:
        on_started()
        if hang:
            await _run_past(timeout, moved_on_here=moved_on_here)
            on_gone(_FAILED)
            msg = f"git ran past its timeout of {timeout}s"
            raise git_cli.GitCliTimeoutError(msg)
        on_gone(_SUCCEEDED)

    return _op


async def _cli(key: str, *, hang: bool, op_timeout: float | None = None) -> None:
    """A git command-line op of the host: by default with a timeout of _SHORT it runs out itself."""
    timeout = _SHORT if op_timeout is None else op_timeout
    await run_git_cli_op(
        _cli_op(hang=hang, timeout=timeout, moved_on_here=op_timeout is None),
        timeout=timeout,
        busy_key=key,
        hosts=(_HOST,),
    )


@pytest.mark.asyncio
async def test_git_command_line_timeouts_limit_the_host_too() -> None:
    for n in range(2):
        with pytest.raises(TimeoutError):
            await _cli(f"cli-{n}", hang=True)

    clock = LoopClock()
    probe = asyncio.ensure_future(_cli("cli-probe", hang=True, op_timeout=_AN_HOUR))
    await _settle()
    with pytest.raises(GitHostShareExceededError):
        await _cli("cli-refused", hang=False)
    clock.advance(2 * _AN_HOUR)
    with pytest.raises(TimeoutError):
        await probe

    await _cli("cli-answer", hang=False)
    await _together(3)


def _clone(
    key: str,
    *,
    answer_after: float | None = None,
    timeout: float = 2 * _AN_HOUR,
    slot_timeout: float = _AN_HOUR,
    gone_after: float | None = None,
) -> asyncio.Future[None]:
    """A git command-line clone of the host with a timeout of its own.

    It gives its slot back after ``slot_timeout`` seconds, as a clone does at
    SCOPES_GIT_FETCH_TIMEOUT: it answers after ``answer_after`` seconds, or
    else stops itself at its timeout, its git gone ``gone_after`` seconds
    after it began (by default 0.02 seconds past its timeout).
    """

    async def _op(*, on_gone: OnGone, on_started: Callable[[], None]) -> None:
        on_started()
        if answer_after is not None:
            await asyncio.sleep(answer_after)
            on_gone(_SUCCEEDED)
            return
        await asyncio.sleep(timeout + 0.02 if gone_after is None else gone_after)
        on_gone(_FAILED)
        msg = f"git ran past its timeout of {timeout}s"
        raise git_cli.GitCliTimeoutError(msg)

    return asyncio.ensure_future(
        run_git_cli_op(
            _op,
            timeout=timeout,
            busy_key=key,
            hosts=(_HOST,),
            slot_timeout=slot_timeout,
        )
    )


async def _let_pass(clock: LoopClock, seconds: float) -> None:
    """Let ``seconds`` go by on the loop's clock for the ops started so far.

    Then let what they were the timeout of run.
    """
    await _settle()
    clock.advance(seconds)
    await _settle()


@pytest.mark.asyncio
async def test_clones_past_their_slot_timeout_count_for_their_host_s_share() -> None:
    """A clone past its slot timeout counts among its host's ops past their timeout.

    A clone past SCOPES_GIT_FETCH_TIMEOUT, its slot given back, runs on to
    its own timeout; it counts among its host's ops past their timeout from
    then, as every op past SCOPES_GIT_FETCH_TIMEOUT does, so a host whose
    clones stall cannot take every SCOPES_GIT_MAX_ZOMBIES slot before they
    reach the clone timeout.

    Mutation: counting a clone only at its own timeout lets the host's
    next op run.
    """
    clock = LoopClock()
    clones = [_clone(f"clone-{n}") for n in range(2)]
    await _let_pass(clock, _AN_HOUR)

    with pytest.raises(GitHostShareExceededError):
        await _cli("cli-refused", hang=False)
    clock.advance(2 * _AN_HOUR)
    for clone in clones:
        with pytest.raises(TimeoutError):
            await clone

    await _cli("cli-answer", hang=False)
    await _together(3)


@pytest.mark.asyncio
async def test_a_clone_that_lands_within_its_own_timeout_is_an_answer() -> None:
    """A clone past its slot timeout that lands within its own timeout is an answer.

    A clone past SCOPES_GIT_FETCH_TIMEOUT that lands within its own timeout
    lifts a limit timeouts in a row set, as an op finishing within its timeout
    does, and is no longer counted once gone.

    Mutation: still counting the two clones once they are gone limits
    the host (its share is 2).
    """
    for n in range(2):
        with pytest.raises(TimeoutError):
            await _cli(f"cli-{n}", hang=True)

    clock = LoopClock()
    for key in ("clone-lands", "clone-lands-too"):
        clone = _clone(key, answer_after=1.5 * _AN_HOUR)
        await _let_pass(clock, 1.5 * _AN_HOUR)
        await clone

    await _together(3)


@pytest.mark.asyncio
async def test_a_clone_past_its_timeout_before_its_slot_timeout_counts_once() -> None:
    """A clone past its own timeout before its slot timeout counts once, and not once gone.

    A clone whose own timeout comes before its slot timeout (a clone
    timeout equal to the fetch timeout: the source's check comes off the
    first only) and whose git is still being stopped at its slot timeout
    counts once among its host's ops past their timeout, and not at all once
    gone.

    Mutation: counting it again at its slot timeout leaves it counted once
    gone, and two such clones limit the host for good.
    """
    clock = LoopClock()
    for n in range(2):
        clone = _clone(
            f"clone-stopped-{n}",
            timeout=_AN_HOUR,
            slot_timeout=2 * _AN_HOUR,
            gone_after=3 * _AN_HOUR,
        )
        for _ in range(3):  # past its timeout, past its slot timeout, then its git gone
            await _let_pass(clock, _AN_HOUR)
        with pytest.raises(TimeoutError):
            await clone
        await _cli(f"cli-answer-{n}", hang=False)

    await _together(3)
    assert drain_git_ops(0)


@pytest.mark.asyncio
async def test_a_local_failure_does_not_lift_the_limit() -> None:
    """A failure on the server's own side does not lift the limit.

    An op that failed on the server's side (GitCliLocalError: a busy clone,
    say) says nothing about its host.
    """
    for n in range(2):
        with pytest.raises(TimeoutError):
            await _cli(f"local-{n}", hang=True)

    async def _busy(*, on_gone: OnGone, on_started: Callable[[], None]) -> Never:
        del on_started  # it fails before git starts
        on_gone(None)
        raise git_cli.GitCliBusyError(128, "fatal: the clone is busy")

    with pytest.raises(git_cli.GitCliBusyError):
        await run_git_cli_op(_busy, timeout=5, busy_key="local-busy", hosts=(_HOST,))

    clock = LoopClock()
    probe = asyncio.ensure_future(_cli("local-probe", hang=True, op_timeout=_AN_HOUR))
    await _settle()
    with pytest.raises(GitHostShareExceededError):
        await _cli("local-refused", hang=False)
    clock.advance(2 * _AN_HOUR)
    with pytest.raises(TimeoutError):
        await probe


@pytest.mark.asyncio
async def test_a_timeout_told_once_the_op_is_gone_counts_for_its_host() -> None:
    """A git op that ends after its first try raises its timeout early, with nothing of it left.

    The host's only op then is gone before its timeout is told, and with it the host's record.
    """

    async def _over_before_its_timeout(*, on_gone: OnGone, on_started: Callable[[], None]) -> Never:
        on_started()
        on_gone(_FAILED)
        msg = "git was stopped after its first try"
        raise git_cli.GitCliTimeoutError(msg)

    for n in range(2):
        with pytest.raises(TimeoutError):
            await run_git_cli_op(
                _over_before_its_timeout,
                timeout=_AN_HOUR,
                busy_key=f"early-{n}",
                hosts=(_HOST,),
            )

    clock = LoopClock()
    probe = asyncio.ensure_future(_cli("early-probe", hang=True, op_timeout=_AN_HOUR))
    await _settle()
    with pytest.raises(GitHostShareExceededError):
        await _cli("early-refused", hang=False)
    clock.advance(2 * _AN_HOUR)
    with pytest.raises(TimeoutError):
        await probe


@contextmanager
def _forked_here() -> Generator[None]:
    """Run the fork handler in this process, as a worker forked now would, until the block ends.

    It runs on stand-ins for the globals it resets that belong to the whole session.

    An op ends against the globals in place when it ends: so an op from
    before the fork must end after the block, and one from inside it within
    the block, or its busy key stays behind in the session's set.
    """
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(git_fetcher_module, "_git_busy_lock", threading.Lock())
        mp.setattr(git_fetcher_module, "_live_ops_semaphores", weakref.WeakKeyDictionary())
        mp.setattr(git_fetcher_module, "_git_busy", set())
        mp.setattr(git_fetcher_module, "_repack_lock_fds", set())
        mp.setattr(git_fetcher_module, "_repack_lock", threading.Lock())
        _reset_git_executor_after_fork()
        yield


@pytest.mark.asyncio
async def test_a_forked_worker_keeps_the_timeouts_not_the_ops(releases: list[_Release]) -> None:
    """A forked worker keeps the master's timeouts of a host, not its ops.

    A worker forked from a master whose preload saw a host's ops hang: the
    master's threads are not the worker's, so its first op of that host runs
    (one at a time), and the timeouts still count.
    """
    first, first_key = await _hang(releases)
    second, second_key = await _hang(releases)

    with _forked_here():
        probe_answers = asyncio.Event()

        async def _probe(*, on_gone: OnGone, on_started: Callable[[], None]) -> None:
            on_started()
            await probe_answers.wait()
            on_gone(_SUCCEEDED)

        probe = asyncio.ensure_future(
            run_git_cli_op(_probe, timeout=_AN_HOUR, busy_key="probe", hosts=(_HOST,))
        )
        await _settle()
        with pytest.raises(GitHostShareExceededError):
            await _answer()
        probe_answers.set()
        await probe
        await _together(3)

    first.set()
    second.set()
    await _wait_until(lambda: not git_op_in_flight(first_key) and not git_op_in_flight(second_key))
    assert drain_git_ops(0)


@pytest.mark.asyncio
async def test_a_clone_from_before_a_fork_counts_nowhere_past_its_slot_timeout(
    releases: list[_Release],
) -> None:
    """A clone from before the fork, past its slot timeout, counts for none of the worker's ops.

    A clone the master started before the fork that passes its slot timeout
    in the worker counts for none of the worker's ops of its host, whose
    record the worker keeps for a timeout of the master's: it is the
    master's op.

    Mutation: counting it there leaves it counted for good (its end counts
    nowhere), and one hung op more then limits the host.
    """
    with pytest.raises(TimeoutError):
        await _cli("before-the-fork", hang=True)
    git_stopped = asyncio.Event()

    async def _stopped_once_the_test_says_so(
        *, on_gone: OnGone, on_started: Callable[[], None]
    ) -> Never:
        on_started()
        await git_stopped.wait()
        on_gone(_FAILED)
        msg = "git ran past its timeout"
        raise git_cli.GitCliTimeoutError(msg)

    clock = LoopClock()
    clone = asyncio.ensure_future(
        run_git_cli_op(
            _stopped_once_the_test_says_so,
            timeout=2 * _AN_HOUR,
            busy_key="clone-before-the-fork",
            hosts=(_HOST,),
            slot_timeout=_AN_HOUR,
        )
    )
    await asyncio.sleep(0)
    assert git_op_in_flight("clone-before-the-fork")

    with _forked_here():
        await _let_pass(clock, _AN_HOUR)
        await _answer()
        release, key = await _hang(releases)
        await _answer()
        release.set()
        await _wait_until(lambda: not git_op_in_flight(key))

    git_stopped.set()
    with pytest.raises(TimeoutError):
        await clone
    assert drain_git_ops(0)


@pytest.mark.parametrize(
    "url",
    [
        "https://Stuck.Example.Test/org/a.git",
        "https://user:token@stuck.example.test:8443/org/b.git",
        "ssh://git@stuck.example.test./org/c.git",
        "git@STUCK.example.test:org/d.git",
        "git://stuck.example.test/e.git",
    ],
)
def test_every_spelling_of_a_host_counts_as_that_host(url: str) -> None:
    assert source_host(url) == _HOST


@pytest.mark.parametrize("url", ["/srv/repo.git", "file:///srv/repo.git", "x::y"])
def test_local_and_unsupported_sources_have_no_host(url: str) -> None:
    assert source_host(url) is None


def _fetcher(tmp_path: Path, url: str) -> GitPolicyFetcher:
    source = GitPolicyScopeSource(
        source_type="git", url=url, branch="main", auth=NoAuthData(auth_type="none")
    )
    return GitPolicyFetcher(tmp_path, "scope-a", source)


@pytest.mark.asyncio
async def test_a_source_on_a_limited_host_is_refused_before_its_name_is_resolved(
    releases: list[_Release], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    looked_up: list[str] = []

    def _getaddrinfo(host: str, *_args: Any, **_kwargs: Any) -> Never:
        looked_up.append(host)
        msg = "no lookups in this test"
        raise OSError(msg)

    monkeypatch.setattr(source_url.socket, "getaddrinfo", _getaddrinfo)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", False)
    await _hang(releases)
    await _hang(releases)

    with pytest.raises(GitHostShareExceededError):
        await _fetcher(tmp_path, f"https://{_HOST}/org/r.git")._clone_measured()

    assert looked_up == []


@pytest.mark.asyncio
async def test_the_policy_repo_url_counts_for_no_host(
    releases: list[_Release], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POLICY_REPO_URL is cloned whatever the state of its host, and counts for no host.

    POLICY_REPO_URL, which the operator sets, is cloned whatever the state
    of its host, and its own timeouts do not count against that host.
    """
    url = "http://127.0.0.1:9/policy.git"  # discard: refused at once
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", url)
    await _hang(releases, host="127.0.0.1")
    await _hang(releases, host="127.0.0.1")

    with pytest.raises(git_cli.GitCliError) as failed:
        await _fetcher(tmp_path, url)._clone_measured()

    assert not isinstance(failed.value, GitConcurrencyLimitExceededError)


# --- the reserve on live git slots ---------------------------------------------


class _HeldOps:
    """Git command-line ops started by name, each holding its slot until ``end`` ends it.

    Each holds its SCOPES_GIT_MAX_WORKERS slot from its start until ``end`` ends it.

    ``started`` is the order they started in.
    """

    def __init__(self) -> None:
        self.started: list[str] = []
        self._ends: dict[str, asyncio.Event] = {}
        self._ops: dict[str, asyncio.Future[None]] = {}

    def start(self, name: str, *hosts: str) -> None:
        end = asyncio.Event()

        async def _op(*, on_gone: OnGone, on_started: Callable[[], None]) -> None:
            on_started()
            self.started.append(name)
            try:
                await end.wait()
            finally:
                on_gone(_SUCCEEDED)

        self._ends[name] = end
        self._ops[name] = asyncio.ensure_future(
            run_git_cli_op(_op, timeout=30, busy_key=f"held-{name}-{next(_keys)}", hosts=hosts)
        )

    async def end(self, name: str) -> None:
        self._ends[name].set()
        await self._ops[name]

    async def cancel(self, name: str) -> None:
        self._ops[name].cancel()
        with pytest.raises(asyncio.CancelledError):
            await self._ops[name]

    async def end_all(self) -> None:
        """End every op that started, and cancel those still waiting for a slot.

        A broken reserve might never give them one.
        """
        for name, end in self._ends.items():
            end.set()
            if name not in self.started:
                self._ops[name].cancel()
        await asyncio.gather(*self._ops.values(), return_exceptions=True)


@pytest_asyncio.fixture
async def held(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_HeldOps]:
    """Held ops, every one ended when the test ends.

    There is no SCOPES_GIT_MAX_ZOMBIES ceiling, so that they wait for nothing but a slot.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_ZOMBIES", 0)
    ops = _HeldOps()
    yield ops
    await ops.end_all()


async def _seen(*hosts: str) -> None:
    """An op of ``hosts`` that answers at once: this worker has seen them."""

    async def _op(*, on_gone: OnGone, on_started: Callable[[], None]) -> None:
        on_started()
        on_gone(_SUCCEEDED)

    await run_git_cli_op(_op, timeout=30, busy_key=f"seen-{next(_keys)}", hosts=hosts)


async def _settle() -> None:
    """Let every op that can take a slot now take it and start."""
    for _ in range(20):
        await asyncio.sleep(0)


def _named(prefix: str, count: int) -> list[str]:
    return [f"{prefix}{n}" for n in range(count)]


@pytest.mark.asyncio
async def test_once_two_hosts_are_seen_one_host_leaves_a_slot_for_the_others(
    held: _HeldOps,
) -> None:
    """Once two hosts are seen, one host's ops leave a slot for the others.

    With 10 workers and two hosts seen, ten ops of one host that do not
    end leave one slot, which the other host's op takes at once; the tenth
    runs once one of its host's ops ends, and not once the other host's does.

    Mutation: no reserve leaves the other host's op waiting for the first
    host's to end.
    """
    await _seen(_OTHER)
    for name in _named("a", 10):
        held.start(name, _HOST)
    held.start("b", _OTHER)

    await _wait_until(lambda: "b" in held.started)
    await _settle()
    assert held.started[:9] == _named("a", 9)
    assert "a9" not in held.started

    await held.end("b")
    await _settle()
    assert "a9" not in held.started

    await held.end("a0")
    await _wait_until(lambda: "a9" in held.started)


@pytest.mark.parametrize(
    ("workers", "one_host_holds"),
    [(1, 1), (2, 1), (3, 2), (9, 8), (10, 9), (11, 10), (19, 18), (20, 18), (25, 23)],
)
@pytest.mark.asyncio
async def test_one_host_holds_all_but_a_tenth_of_the_workers(
    workers: int, one_host_holds: int, held: _HeldOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once two hosts are seen, one host's live ops hold all but a tenth of the slots.

    Once two hosts are seen, one host's live ops hold at most
    max(1, workers - max(1, workers // 10)) slots, and its next op waits for
    one of them to end.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_WORKERS", workers)
    shutdown_git_executor()
    await _seen(_OTHER)
    names = _named("a", workers)
    for name in names:
        held.start(name, _HOST)
    await _settle()
    assert held.started == names[:one_host_holds]

    for name in names:
        await held.end(name)
    assert held.started == names


@pytest.mark.asyncio
async def test_a_worker_that_has_seen_one_host_lets_it_take_every_slot(held: _HeldOps) -> None:
    for name in _named("a", 11):
        held.start(name, _HOST)
    await _settle()
    assert held.started == _named("a", 10)

    await held.end("a0")
    await _wait_until(lambda: "a10" in held.started)


@pytest.mark.asyncio
async def test_the_addresses_of_one_name_are_one_host(held: _HeldOps) -> None:
    """The addresses of one host name are one host seen.

    An op counts for its host name and the addresses it was checked at,
    as SCOPES_GIT_HOST_SHARE counts it: one name at many addresses is one
    host seen.

    Mutation: counting every address as a host seen caps the name.
    """
    for n, name in enumerate(_named("a", 10)):
        held.start(name, _HOST, f"192.0.2.{n}")
    await _settle()
    assert held.started == _named("a", 10)


@pytest.mark.asyncio
async def test_the_names_of_one_address_hold_its_slots_together(held: _HeldOps) -> None:
    """The names of one address hold its slots together.

    Two names at one address are two hosts seen, and their ops count for
    that address as well: together they hold all but the slot an op of
    another address takes.
    """
    for n in range(5):
        held.start(f"x{n}", "x.example.test", "192.0.2.1")
        held.start(f"y{n}", "y.example.test", "192.0.2.1")
    await _settle()
    assert len(held.started) == 9

    held.start("z", "z.example.test", "192.0.2.2")
    await _wait_until(lambda: "z" in held.started)
    assert len(held.started) == 10


@pytest.mark.asyncio
async def test_an_op_with_no_host_is_no_host_seen(held: _HeldOps) -> None:
    """An op of POLICY_REPO_URL, or a repack, counts for no host."""
    await _seen()
    for name in _named("a", 10):
        held.start(name, _HOST)
    await _settle()
    assert held.started == _named("a", 10)


@pytest.mark.asyncio
async def test_an_op_with_no_host_takes_the_slot_the_reserve_keeps(held: _HeldOps) -> None:
    await _seen(_OTHER)
    for name in _named("a", 10):
        held.start(name, _HOST)
    held.start("local")
    await _wait_until(lambda: "local" in held.started)
    assert "a9" not in held.started


@pytest.mark.asyncio
async def test_with_one_worker_nothing_is_capped(
    held: _HeldOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation: a cap of all but one slot leaves one worker's host no slot at all."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_WORKERS", 1)
    shutdown_git_executor()
    await _seen(_OTHER)
    held.start("a", _HOST)
    held.start("b", _OTHER)
    await _settle()
    assert held.started == ["a"]

    await held.end("a")
    await _wait_until(lambda: "b" in held.started)


@pytest.mark.asyncio
async def test_a_host_s_ops_start_in_the_order_they_asked(held: _HeldOps) -> None:
    await _seen(_OTHER)
    for name in _named("a", 12):
        held.start(name, _HOST)
    held.start("b", _OTHER)
    await _wait_until(lambda: "b" in held.started)

    for n in range(3):
        await held.end(f"a{n}")
        await _settle()

    assert held.started == [*_named("a", 9), "b", "a9", "a10", "a11"]


@pytest.mark.asyncio
async def test_an_op_held_back_keeps_later_ops_of_its_address_behind_it(held: _HeldOps) -> None:
    """An op held back at its name's cap keeps later ops of its address behind it.

    A host's order holds for each host an op counts for: an op of another
    name at the same address does not pass an op held back at its name's
    cap, though a slot is free, which an op of another address then takes.

    Mutation: letting it pass starts c at once.
    """
    await _seen(_OTHER)
    for name in _named("a", 9):
        held.start(name, _HOST, "192.0.2.1")
    held.start("a9", _HOST, "192.0.2.2")
    held.start("c", "c.example.test", "192.0.2.2")
    await _settle()
    assert held.started == _named("a", 9)

    held.start("b", _OTHER, "192.0.2.3")
    await _wait_until(lambda: "b" in held.started)
    await held.end("a0")
    await _wait_until(lambda: "a9" in held.started)
    await held.end("b")
    await _wait_until(lambda: "c" in held.started)
    assert held.started[9:] == ["b", "a9", "c"]


@pytest.mark.asyncio
async def test_an_op_cancelled_while_it_waits_gives_up_its_place(held: _HeldOps) -> None:
    await _seen(_OTHER)
    for name in _named("a", 11):
        held.start(name, _HOST)
    await _settle()
    await held.cancel("a9")

    await held.end("a0")
    await _wait_until(lambda: "a10" in held.started)
    assert "a9" not in held.started

    await held.end_all()
    slots = _get_live_ops_semaphore()
    for _ in range(10):
        await asyncio.wait_for(slots.acquire(), 30)
    assert slots.locked()
    for _ in range(10):
        slots.release()


@pytest.mark.asyncio
async def test_an_op_cancelled_while_held_back_lets_the_op_behind_it_start(
    held: _HeldOps,
) -> None:
    """An op cancelled while held back lets the op behind it take the free slot at once.

    An op of another address waits behind an op of its name held back at
    its address's cap, though a slot is free; once that op is cancelled, it
    takes the free slot at once, with no other op ending.

    Mutation: a cancel that leaves the op in the queue, or hands out no
    slot, leaves q waiting for the next op to end.
    """
    await _seen(_OTHER)
    for name in _named("x", 9):
        held.start(name, "x.example.test", "192.0.2.1")
    held.start("p", _HOST, "192.0.2.1")
    held.start("q", _HOST, "192.0.2.2")
    await _settle()
    assert held.started == _named("x", 9)

    await held.cancel("p")
    await _settle()

    assert held.started == [*_named("x", 9), "q"]


class _Store:
    def __init__(self, scopes: Iterable[Scope]) -> None:
        self._scopes = {scope.scope_id: scope for scope in scopes}

    async def all(self) -> list[Scope]:
        return list(self._scopes.values())

    async def get(self, scope_id: str) -> Scope:
        return self._scopes[scope_id]


def _scope_at(scope_id: str, url: str) -> Scope:
    return Scope(
        scope_id=scope_id,
        policy=GitPolicyScopeSource(source_type="git", url=url, branch="main", auth=NoAuthData()),
    )


def _held_pass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scopes: list[Scope],
    *,
    ends_at_once: Collection[str] = (),
) -> tuple[asyncio.Future[None], list[str], asyncio.Event]:
    """Start a sync pass of ``scopes`` whose syncs hold their slot until the test says so.

    Its syncs, but those of ``ends_at_once``, hold their slot until the event returned
    is set. Returns the pass, the scope ids in the order their syncs started, and the event.
    """
    svc = ScopesService(
        base_dir=tmp_path,
        scopes=cast(ScopeRepository, _Store(scopes)),
        pubsub_endpoint=cast(PubSubEndpoint, NullPubSub()),
    )
    started: list[str] = []
    end = asyncio.Event()

    async def _sync_scope(*, scope_id: str, **_kwargs: Any) -> None:
        started.append(scope_id)
        if scope_id not in ends_at_once:
            await end.wait()

    monkeypatch.setattr(svc, "sync_scope", _sync_scope)
    sync_pass = asyncio.ensure_future(svc.sync_scopes(run_due_repacks=False))
    return sync_pass, started, end


async def _stop(sync_pass: asyncio.Future[None]) -> None:
    """Cancel a pass whose test failed, whose scopes a broken reserve might never give a slot."""
    sync_pass.cancel()
    await asyncio.gather(sync_pass, return_exceptions=True)


def _on(host: str, prefix: str, count: int) -> list[Scope]:
    return [_scope_at(name, f"https://{host}/org/{name}.git") for name in _named(prefix, count)]


@pytest.mark.asyncio
async def test_a_sync_pass_keeps_a_slot_for_the_scopes_of_its_other_hosts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sync pass keeps a slot for the scopes of its other hosts.

    A pass takes a SCOPES_GIT_MAX_WORKERS slot for each scope it syncs in
    its first phase before that scope's git op asks for a live one; with its
    scopes on two hosts, one host's scopes first in line leave a slot, which
    the other host's scope takes at once.

    Mutation: without the reserve there, ten scopes of one host take every
    slot of the pass, and the other host's scope waits for them.
    """
    scopes = [*_on(_HOST, "a", 12), *_on(_OTHER, "b", 1)]
    sync_pass, started, end = _held_pass(tmp_path, monkeypatch, scopes, ends_at_once={"b0"})
    try:
        await _wait_until(lambda: "b0" in started)
        await _settle()
        assert sorted(started) == sorted([*_named("a", 9), "b0"])
    except BaseException:
        await _stop(sync_pass)
        raise
    end.set()
    await sync_pass


@pytest.mark.asyncio
async def test_a_sync_pass_of_one_host_lets_it_take_every_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scopes on POLICY_REPO_URL count for no host, as their ops do."""
    policy_repo = f"https://{_OTHER}/org/policy.git"
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", policy_repo)
    scopes = [*_on(_HOST, "a", 12), _scope_at("p", policy_repo)]
    sync_pass, started, end = _held_pass(tmp_path, monkeypatch, scopes)
    try:
        await _wait_until(lambda: len(started) == 10)
        await _settle()
        assert sorted(started) == sorted(_named("a", 10))
    except BaseException:
        await _stop(sync_pass)
        raise
    end.set()
    await sync_pass
