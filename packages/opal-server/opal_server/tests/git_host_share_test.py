"""SCOPES_GIT_HOST_SHARE: the scope git ops of one source host that stops
answering may take only a share of SCOPES_GIT_MAX_ZOMBIES.

Once that many of a host's ops are past their timeout and still running, or
that many of them timed out in a row, the host gets one op at a time: a new op
of its sources is refused while another is in flight, and the first op that
finishes within its timeout lifts this. A host whose ops answer is never
limited, so sources that all live on one host sync as before.
"""

import asyncio
import threading
from contextlib import contextmanager

import pytest
from opal_common.monitoring import metrics
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.tests.log_capture import capture_records
from opal_server import git_cli
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.git_fetcher import (
    GitConcurrencyLimitExceeded,
    GitHostShareExceeded,
    GitPolicyFetcher,
    _reset_git_executor_after_fork,
    drain_git_ops,
    git_op_in_flight,
    run_git_cli_op,
    run_in_git_executor,
    shutdown_git_executor,
)
from opal_server.scopes.source_url import source_host

_HOST = "stuck.example.test"
_OTHER = "fine.example.test"


@pytest.fixture(autouse=True)
def _share(monkeypatch):
    """A share of 2 ops: SCOPES_GIT_MAX_ZOMBIES 4, the default share 0.5."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_ZOMBIES", 4)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_WORKERS", 10)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_HOST_SHARE", 0.5)
    shutdown_git_executor()
    yield
    shutdown_git_executor()


@pytest.fixture
def releases():
    """Events the hung ops of a test wait on, all set when it ends."""
    events = []
    yield events
    for event in events:
        event.set()


@pytest.fixture
def refusals(monkeypatch):
    counted = []

    def _increment(metric, value=1, tags=None):
        if metric == "opal_server.scopes.git_ops_refused":
            counted.append(dict(tags or {}))

    monkeypatch.setattr(metrics, "increment", _increment)
    return counted


_keys = iter(range(1_000_000))


async def _hang(releases, host=_HOST, timeout=0.05):
    """One libgit2-style op of ``host`` that outlives its timeout and keeps
    running until released (at the latest when the test ends); the event that
    releases it, and its busy key."""
    release = threading.Event()
    releases.append(release)
    key = f"hung-{next(_keys)}"
    with pytest.raises(TimeoutError):
        await run_in_git_executor(
            release.wait, 30, timeout=timeout, busy_key=key, hosts=(host,)
        )
    return release, key


async def _hang_and_return(releases):
    """An op of the host that times out, then returns."""
    release, key = await _hang(releases)
    release.set()
    await _wait_until(lambda: not git_op_in_flight(key))


async def _together(n, releases, host=_HOST):
    """``n`` ops of ``host`` in flight at once, then answering: their results,
    or the refusal of one."""
    release = threading.Event()
    releases.append(release)
    ops = [
        asyncio.ensure_future(
            run_in_git_executor(release.wait, 5, timeout=5, hosts=(host,))
        )
        for _ in range(n)
    ]
    await asyncio.sleep(0.05)
    release.set()
    return await asyncio.gather(*ops)


async def _answer(host=_HOST, value="ok"):
    return await run_in_git_executor(lambda: value, timeout=5, hosts=(host,))


async def _wait_until(predicate, seconds=5.0):
    for _ in range(int(seconds / 0.01)):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


def test_the_default_share_is_half():
    assert OpalServerConfig(prefix="OPAL_").SCOPES_GIT_HOST_SHARE == 0.5


@pytest.mark.asyncio
async def test_a_host_whose_ops_hang_is_refused_at_its_share(releases, refusals):
    await _hang(releases)
    await _hang(releases)

    with pytest.raises(GitHostShareExceeded) as refused:
        await _answer()

    assert isinstance(refused.value, GitConcurrencyLimitExceeded)
    assert _HOST in str(refused.value) and "SCOPES_GIT_HOST_SHARE" in str(refused.value)
    assert refusals == [{"pid": refusals[0]["pid"], "reason": "host_share"}]


@pytest.mark.asyncio
async def test_other_hosts_and_hostless_ops_keep_running(releases):
    await _hang(releases)
    await _hang(releases)

    assert await _answer(host=_OTHER, value="other") == "other"
    assert await run_in_git_executor(lambda: "local", timeout=5) == "local"


@pytest.mark.asyncio
async def test_below_its_share_a_host_is_not_limited(releases):
    await _hang(releases)

    assert await _answer() == "ok"


@pytest.mark.asyncio
async def test_a_host_whose_ops_answer_is_never_limited(releases):
    assert await _together(12, releases) == [True] * 12


@pytest.mark.asyncio
async def test_the_refusal_ends_once_the_hung_ops_return(releases):
    first, first_key = await _hang(releases)
    second, second_key = await _hang(releases)
    with pytest.raises(GitHostShareExceeded):
        await _answer()

    first.set()
    second.set()
    await _wait_until(
        lambda: not git_op_in_flight(first_key) and not git_op_in_flight(second_key)
    )

    assert await _answer() == "ok"
    assert await _together(3, releases) == [True] * 3


@pytest.mark.asyncio
async def test_timeouts_in_a_row_leave_the_host_one_op_at_a_time(releases):
    """Ops that time out and end at once (as git command-line ops do once
    stopped) still count: after two timeouts in a row, one op runs at a time,
    and the first that finishes within its timeout lifts the limit."""
    for _ in range(2):
        await _hang_and_return(releases)

    probe_release = threading.Event()
    releases.append(probe_release)
    probe = asyncio.ensure_future(
        run_in_git_executor(probe_release.wait, 30, timeout=5, hosts=(_HOST,))
    )
    await asyncio.sleep(0.05)
    with pytest.raises(GitHostShareExceeded):
        await _answer()

    probe_release.set()
    assert await probe is True
    assert await _together(3, releases) == [True] * 3


@pytest.mark.asyncio
async def test_answers_between_timeouts_keep_the_host_unlimited(releases):
    for _ in range(3):
        await _hang_and_return(releases)
        assert await _answer() == "ok"

    assert await _together(3, releases) == [True] * 3


@pytest.mark.asyncio
async def test_an_op_admitted_before_the_host_was_limited_is_refused_at_its_slot(
    releases, monkeypatch
):
    """An op that waited for a git slot while its host reached its share is
    refused once it gets the slot, instead of adding to the host's hung ops."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_WORKERS", 1)
    shutdown_git_executor()
    await _hang(releases)
    holder_release = threading.Event()
    releases.append(holder_release)
    holder = asyncio.ensure_future(
        run_in_git_executor(holder_release.wait, 30, timeout=0.3, hosts=(_HOST,))
    )
    await asyncio.sleep(0.05)
    waiting = asyncio.ensure_future(_answer())
    await asyncio.sleep(0.05)
    assert not waiting.done()

    with pytest.raises(TimeoutError):
        await holder
    with pytest.raises(GitHostShareExceeded):
        await waiting


@pytest.mark.asyncio
async def test_the_refusal_is_logged_once_per_episode(releases):
    await _hang(releases)
    await _hang(releases)

    with capture_records() as logs:
        for _ in range(3):
            with pytest.raises(GitHostShareExceeded):
                await _answer()

    errors = [r["message"] for r in logs.emitted if r["level"].name == "ERROR"]
    assert len(errors) == 1, errors
    assert _HOST in errors[0] and "SCOPES_GIT_HOST_SHARE" in errors[0]


@pytest.mark.parametrize("share", [1.0, 2.0, 0.0, -0.5, float("nan"), float("inf")])
@pytest.mark.asyncio
async def test_a_share_outside_zero_to_one_sets_no_limit(share, releases, monkeypatch):
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_HOST_SHARE", share)
    for _ in range(3):
        await _hang(releases)

    assert await _answer() == "ok"


@pytest.mark.parametrize("ceiling", [0, -1])
@pytest.mark.asyncio
async def test_no_ceiling_means_no_limit_per_host(ceiling, releases, monkeypatch):
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_ZOMBIES", ceiling)
    for _ in range(3):
        await _hang(releases)

    assert await _answer() == "ok"


@pytest.mark.asyncio
async def test_the_share_rounds_up(releases, monkeypatch):
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_ZOMBIES", 5)
    await _hang(releases)
    await _hang(releases)
    assert await _answer() == "ok"  # ceil(0.5 * 5) = 3

    await _hang(releases)
    with pytest.raises(GitHostShareExceeded):
        await _answer()


def _cli_op(*, hang: bool, timeout: float):
    """A git command-line op that, like cli_fetch, stops itself at its timeout,
    or answers at once."""

    async def _op(*, on_gone):
        if hang:
            await asyncio.sleep(timeout + 0.02)
            on_gone(False)
            raise git_cli.GitCliTimeoutError(f"git ran past its timeout of {timeout}s")
        on_gone(True)

    return _op


async def _cli(hang: bool, key: str, timeout: float = 0.05):
    await run_git_cli_op(
        _cli_op(hang=hang, timeout=timeout),
        timeout=timeout,
        busy_key=key,
        hosts=(_HOST,),
    )


@pytest.mark.asyncio
async def test_git_command_line_timeouts_limit_the_host_too():
    for n in range(2):
        with pytest.raises(TimeoutError):
            await _cli(True, f"cli-{n}")

    probe = asyncio.ensure_future(_cli(True, "cli-probe", timeout=0.3))
    await asyncio.sleep(0.05)
    with pytest.raises(GitHostShareExceeded):
        await _cli(False, "cli-refused")
    with pytest.raises(TimeoutError):
        await probe

    await _cli(False, "cli-answer")
    assert await _together(3, []) == [True] * 3


def _clone(
    key: str,
    *,
    answer_after=None,
    timeout: float = 1.0,
    slot_timeout: float = 0.05,
    gone_after=None,
):
    """A git command-line clone of the host with a timeout of its own, which
    gives its slot back after ``slot_timeout`` seconds, as a clone does at
    SCOPES_GIT_FETCH_TIMEOUT: it answers after ``answer_after`` seconds, or
    else stops itself at its timeout, its git gone ``gone_after`` seconds
    after it began (by default 0.02 seconds past its timeout)."""

    async def _op(*, on_gone):
        if answer_after is not None:
            await asyncio.sleep(answer_after)
            on_gone(True)
            return
        await asyncio.sleep(timeout + 0.02 if gone_after is None else gone_after)
        on_gone(False)
        raise git_cli.GitCliTimeoutError(f"git ran past its timeout of {timeout}s")

    return asyncio.ensure_future(
        run_git_cli_op(
            _op,
            timeout=timeout,
            busy_key=key,
            hosts=(_HOST,),
            slot_timeout=slot_timeout,
        )
    )


@pytest.mark.asyncio
async def test_clones_past_their_slot_timeout_count_for_their_host_s_share():
    """A clone past SCOPES_GIT_FETCH_TIMEOUT, its slot given back, runs on to
    its own timeout; it counts among its host's ops past their timeout from
    then, as every op past SCOPES_GIT_FETCH_TIMEOUT does, so a host whose
    clones stall cannot take every SCOPES_GIT_MAX_ZOMBIES slot before they
    reach the clone timeout.

    Mutation: counting a clone only at its own timeout lets the host's
    next op run.
    """
    clones = [_clone(f"clone-{n}") for n in range(2)]
    await asyncio.sleep(0.2)

    with pytest.raises(GitHostShareExceeded):
        await _cli(False, "cli-refused")
    for clone in clones:
        with pytest.raises(TimeoutError):
            await clone

    await _cli(False, "cli-answer")
    assert await _together(3, []) == [True] * 3


@pytest.mark.asyncio
async def test_a_clone_that_lands_within_its_own_timeout_is_an_answer():
    """A clone past SCOPES_GIT_FETCH_TIMEOUT that lands within its own timeout
    lifts a limit timeouts in a row set, as an op finishing within its timeout
    does, and is no longer counted once gone.

    Mutation: still counting the two clones once they are gone limits
    the host (its share is 2).
    """
    for n in range(2):
        with pytest.raises(TimeoutError):
            await _cli(True, f"cli-{n}")

    await _clone("clone-lands", answer_after=0.2)
    await _clone("clone-lands-too", answer_after=0.2)

    assert await _together(3, []) == [True] * 3


@pytest.mark.asyncio
async def test_a_clone_past_its_timeout_before_its_slot_timeout_counts_once():
    """A clone whose own timeout comes before its slot timeout (a clone
    timeout equal to the fetch timeout: the source's check comes off the
    first only) and whose git is still being stopped at its slot timeout
    counts once among its host's ops past their timeout, and not at all once
    gone.

    Mutation: counting it again at its slot timeout leaves it counted once
    gone, and two such clones limit the host for good.
    """
    for n in range(2):
        with pytest.raises(TimeoutError):
            await _clone(
                f"clone-stopped-{n}", timeout=0.05, slot_timeout=0.1, gone_after=0.15
            )
        await _cli(False, f"cli-answer-{n}")

    assert await _together(3, []) == [True] * 3
    assert drain_git_ops(0)


@pytest.mark.asyncio
async def test_a_local_failure_does_not_lift_the_limit():
    """An op that failed on the server's side (GitCliLocalError: a busy clone,
    say) says nothing about its host."""
    for n in range(2):
        with pytest.raises(TimeoutError):
            await _cli(True, f"local-{n}")

    async def _busy(*, on_gone):
        on_gone(None)
        raise git_cli.GitCliBusyError(128, "fatal: the clone is busy")

    with pytest.raises(git_cli.GitCliBusyError):
        await run_git_cli_op(_busy, timeout=5, busy_key="local-busy", hosts=(_HOST,))

    probe = asyncio.ensure_future(_cli(True, "local-probe", timeout=0.3))
    await asyncio.sleep(0.05)
    with pytest.raises(GitHostShareExceeded):
        await _cli(False, "local-refused")
    with pytest.raises(TimeoutError):
        await probe


@contextmanager
def _forked_here():
    """Run the fork handler in this process, as a worker forked now would, on
    stand-ins for the globals it resets that belong to the whole session,
    until the block ends.

    An op ends against the globals in place when it ends: so an op from
    before the fork must end after the block, and one from inside it within
    the block, or its busy key stays behind in the session's set.
    """
    import weakref

    import opal_server.git_fetcher as gf

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(gf, "_git_busy_lock", threading.Lock())
        mp.setattr(gf, "_live_ops_semaphores", weakref.WeakKeyDictionary())
        mp.setattr(gf, "_git_busy", set())
        mp.setattr(gf, "_repack_lock_fds", set())
        mp.setattr(gf, "_repack_lock", threading.Lock())
        _reset_git_executor_after_fork()
        yield


@pytest.mark.asyncio
async def test_a_forked_worker_keeps_the_timeouts_not_the_ops(releases):
    """A worker forked from a master whose preload saw a host's ops hang: the
    master's threads are not the worker's, so its first op of that host runs
    (one at a time), and the timeouts still count."""
    first, first_key = await _hang(releases)
    second, second_key = await _hang(releases)

    with _forked_here():
        probe_release = threading.Event()
        releases.append(probe_release)
        probe = asyncio.ensure_future(
            run_in_git_executor(probe_release.wait, 30, timeout=5, hosts=(_HOST,))
        )
        await asyncio.sleep(0.05)
        with pytest.raises(GitHostShareExceeded):
            await _answer()
        probe_release.set()
        assert await probe is True
        assert await _together(3, releases) == [True] * 3

    first.set()
    second.set()
    await _wait_until(
        lambda: not git_op_in_flight(first_key) and not git_op_in_flight(second_key)
    )
    assert drain_git_ops(0)


@pytest.mark.asyncio
async def test_a_clone_from_before_a_fork_counts_nowhere_past_its_slot_timeout(
    releases,
):
    """A clone the master started before the fork that passes its slot timeout
    in the worker counts for none of the worker's ops of its host, whose
    record the worker keeps for a timeout of the master's: it is the
    master's op.

    Mutation: counting it there leaves it counted for good (its end counts
    nowhere), and one hung op more then limits the host.
    """
    with pytest.raises(TimeoutError):
        await _cli(True, "before-the-fork")
    git_stopped = asyncio.Event()

    async def _stopped_once_the_test_says_so(*, on_gone):
        await git_stopped.wait()
        on_gone(False)
        raise git_cli.GitCliTimeoutError("git ran past its timeout of 5s")

    clone = asyncio.ensure_future(
        run_git_cli_op(
            _stopped_once_the_test_says_so,
            timeout=5.0,
            busy_key="clone-before-the-fork",
            hosts=(_HOST,),
            slot_timeout=0.05,
        )
    )
    await asyncio.sleep(0)
    assert git_op_in_flight("clone-before-the-fork")

    with _forked_here():
        await asyncio.sleep(0.1)
        assert await _answer() == "ok"
        release, key = await _hang(releases)
        assert await _answer() == "ok"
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
def test_every_spelling_of_a_host_counts_as_that_host(url):
    assert source_host(url) == _HOST


@pytest.mark.parametrize("url", ["/srv/repo.git", "file:///srv/repo.git", "x::y"])
def test_local_and_unsupported_sources_have_no_host(url):
    assert source_host(url) is None


def _fetcher(tmp_path, url):
    source = GitPolicyScopeSource(
        source_type="git", url=url, branch="main", auth=NoAuthData(auth_type="none")
    )
    return GitPolicyFetcher(tmp_path, "scope-a", source)


@pytest.mark.asyncio
async def test_a_source_on_a_limited_host_is_refused_before_its_name_is_resolved(
    releases, tmp_path, monkeypatch
):
    from opal_server.scopes import source_url

    looked_up = []

    def _getaddrinfo(host, *args, **kwargs):
        looked_up.append(host)
        raise OSError("no lookups in this test")

    monkeypatch.setattr(source_url.socket, "getaddrinfo", _getaddrinfo)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", False)
    await _hang(releases)
    await _hang(releases)

    with pytest.raises(GitHostShareExceeded):
        await _fetcher(tmp_path, f"https://{_HOST}/org/r.git")._clone_repository()

    assert looked_up == []


@pytest.mark.fetch_backend("libgit2")
@pytest.mark.asyncio
async def test_the_policy_repo_url_counts_for_no_host(releases, tmp_path, monkeypatch):
    """POLICY_REPO_URL, which the operator sets, is cloned whatever the state
    of its host, and its own timeouts do not count against that host."""
    url = "http://127.0.0.1:9/policy.git"  # discard: refused at once
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", url)
    await _hang(releases, host="127.0.0.1")
    await _hang(releases, host="127.0.0.1")

    with pytest.raises(Exception) as failed:
        await _fetcher(tmp_path, url)._clone_repository()

    assert not isinstance(failed.value, GitConcurrencyLimitExceeded)
