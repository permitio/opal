"""SCOPES_GIT_RECLONE_HUNG_ON_START: a server start deletes the clones left marked as hung.

SCOPES_GIT_RECLONE_HUNG_ON_START: a fetch or clone that outlives its timeout
leaves a marker of its own beside its clone for as long as it lingers, and any
later successful fetch or clone of that source removes them all; a server start
deletes each clone this host left marked before the preload's sync, which clones
it fresh.
"""

import asyncio
import fcntl
import hashlib
import itertools
import os
import shutil
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Never, TypedDict, cast

import opal_common.logger as opal_common_logger
import opal_server.git_fetcher as git_fetcher_module
import opal_server.scopes.purge as purge_module
import opal_server.scopes.task as task_module
import pygit2
import pytest
from opal_common.schemas.policy_source import (
    GitHubTokenAuthData,
    GitPolicyScopeSource,
    NoAuthData,
)
from opal_common.tests.log_capture import capture_records
from opal_common.tests.loop_clock import LoopClock
from opal_server import git_cli
from opal_server.config import opal_server_config
from opal_server.git_fetcher import (
    SOURCE_ID_RE,
    GitPolicyFetcher,
    clear_hung_markers,
    hung_marker_dir,
    reclone_hung_scope_clones,
    run_git_cli_op,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator, Sequence
    from collections.abc import Set as AbstractSet

    from opal_server.git_cli import OnGone

# The timeout of an op that ends by itself, or that the test ends by moving the
# loop's clock (LoopClock) on by as much.
_AN_HOUR = 3600.0

HOST = git_fetcher_module._HUNG_MARKER_HOST


def _sid(n: int, shard: int = 0) -> str:
    return f"{n:064x}-{shard}"


def _root(base: Path) -> Path:
    return GitPolicyFetcher.base_dir(base)


def _mark(clone: Path, host: str | None = None) -> Path:
    d = hung_marker_dir(clone)
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{host or HOST}-1234-0"
    f.write_text("")
    return f


def _clone_dir(base: Path, name: str, *, hung: bool = False) -> Path:
    clone = _root(base) / name
    (clone / ".git").mkdir(parents=True)
    (clone / ".git" / "FETCH_HEAD").write_text("x\n")
    if hung:
        _mark(clone)
    return clone


def _markers(clone: Path) -> list[str]:
    d = hung_marker_dir(clone)
    return sorted(p.name for p in d.iterdir()) if d.is_dir() else []


@pytest.fixture(autouse=True)
def _clean_fetcher_state() -> Iterator[None]:
    for d in (
        GitPolicyFetcher.repos,
        GitPolicyFetcher.repos_last_fetched,
        GitPolicyFetcher.repo_locks,
    ):
        d.clear()
    yield
    for d in (
        GitPolicyFetcher.repos,
        GitPolicyFetcher.repos_last_fetched,
        GitPolicyFetcher.repo_locks,
    ):
        d.clear()


@pytest.fixture
def on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_RECLONE_HUNG_ON_START", True)


async def _until(predicate: Callable[[], object], seconds: float = 30.0) -> None:
    """Bounded poll for a condition another thread sets."""

    async def _wait() -> None:
        # Another thread sets the condition, and sets no event with it.
        while not predicate():  # noqa: ASYNC110
            await asyncio.sleep(0.01)

    await asyncio.wait_for(_wait(), seconds)
    await asyncio.sleep(0)  # the wait for git, queued as git started, sets its limit


def _join_marker_threads(timeout: float = 30.0) -> None:
    """Wait for every marker housekeeping thread to finish."""
    for t in threading.enumerate():
        if t.name == "opal-git-hung-marker":
            t.join(timeout)
            assert not t.is_alive(), "a marker thread is stuck"


@pytest.fixture
def warnings_logged() -> Iterator[list[str]]:
    """The messages logged at WARNING or above while the test runs."""
    messages: list[str] = []
    sink = opal_common_logger.logger.add(
        lambda m: messages.append(m.record["message"]), level="WARNING"
    )
    yield messages
    opal_common_logger.logger.remove(sink)


def test_markers_sit_beside_the_clone() -> None:
    clone = Path("/x/git_sources") / _sid(1)
    assert hung_marker_dir(clone) == Path("/x/git_sources") / f"{_sid(1)}.hung"


def test_purge_validates_ids_with_the_same_pattern() -> None:
    assert purge_module.SOURCE_ID_RE is SOURCE_ID_RE
    assert SOURCE_ID_RE.match(_sid(1))
    assert not SOURCE_ID_RE.match(_sid(1) + "\n")


# --- the marker, in run_git_cli_op ----------------------------------------------------

_op_keys = itertools.count()


def _held(release: asyncio.Event, *, succeeded: bool = False) -> Callable[..., Awaitable[None]]:
    """A git command-line op that runs until ``release`` is set, and is then gone.

    A git command-line op that runs until ``release`` is set, past its
    timeout if the test lets it, and is then gone: a success, or else, as
    cli_fetch past its timeout, a GitCliTimeoutError.
    """

    async def _op(*, on_gone: OnGone, on_started: Callable[[], None]) -> None:
        on_started()
        await release.wait()
        on_gone(succeeded)
        if not succeeded:
            msg = "git ran past its timeout"
            raise git_cli.GitCliTimeoutError(msg)

    return _op


async def _answers(*, on_gone: OnGone, on_started: Callable[[], None]) -> None:
    """A git command-line op that succeeds at once."""
    on_started()
    on_gone(True)  # noqa: FBT003  # OnGone takes how the op went positionally


def _cli_op(
    op: Callable[..., Awaitable[None]],
    marker_dir: Path,
    *,
    timeout: float = 0.05,
    mark_when_hung: bool = True,
) -> asyncio.Task[None]:
    """``op`` under run_git_cli_op, with its hung-op marker in ``marker_dir``."""
    return asyncio.ensure_future(
        run_git_cli_op(
            op,
            timeout=timeout,
            busy_key=f"marker-{next(_op_keys)}",
            marker_dir=marker_dir,
            mark_when_hung=mark_when_hung,
        )
    )


@pytest.mark.asyncio
async def test_an_unwritable_marker_is_logged_not_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, warnings_logged: list[str]
) -> None:
    blocker = tmp_path / "a-file"
    blocker.write_text("")
    d = blocker / "m.hung"  # its parent is a file: cannot be created
    raised: list[BaseException | None] = []
    monkeypatch.setattr(threading, "excepthook", lambda a: raised.append(a.exc_value))
    release = asyncio.Event()
    op = _cli_op(_held(release), d)
    await _until(lambda: any("Could not write hung-op marker" in m for m in warnings_logged))
    _join_marker_threads()
    release.set()
    with pytest.raises(git_cli.GitCliTimeoutError):  # the op's own, nothing else
        await op
    assert raised == []  # the marker thread logged, it did not raise


@pytest.mark.asyncio
async def test_a_stalled_marker_write_delays_neither_the_op_nor_its_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stalled marker write delays neither the op nor its live-op slot.

    The volume the marker sits on may be what is stalled: the op must end,
    and its live-op slot be free for the next op, while the write, off the
    event loop, still waits. The op returned before the write ended, so the
    write removes the marker it made.
    """
    d = tmp_path / "m.hung"
    loop_thread = threading.get_ident()
    writers: list[int] = []
    resume_write, written = threading.Event(), threading.Event()
    real_touch = Path.touch

    def _stalled_touch(self: Path, *a: Any, **k: Any) -> None:
        writers.append(threading.get_ident())
        resume_write.wait(60)  # longer than a test may take
        real_touch(self, *a, **k)
        written.set()

    monkeypatch.setattr(Path, "touch", _stalled_touch)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_WORKERS", 1)
    git_fetcher_module._live_ops_semaphores.clear()
    release = asyncio.Event()
    op = _cli_op(_held(release), d)
    await _until(lambda: writers)  # past its timeout, its marker being written
    release.set()
    with pytest.raises(git_cli.GitCliTimeoutError):
        await op
    # The single slot is free again: another op runs while the write stalls.
    await _cli_op(_answers, tmp_path / "other.hung")
    assert not written.is_set()
    assert loop_thread not in writers
    resume_write.set()
    _join_marker_threads()
    assert written.is_set()
    assert not any(d.iterdir())
    git_fetcher_module._live_ops_semaphores.clear()


@pytest.mark.asyncio
async def test_one_op_returning_does_not_clear_another_ops_marker(tmp_path: Path) -> None:
    d = tmp_path / "m.hung"
    first, second = asyncio.Event(), asyncio.Event()
    ops = [_cli_op(_held(ev), d) for ev in (first, second)]
    await _until(lambda: d.is_dir() and len(list(d.iterdir())) == 2)
    first.set()
    await _until(lambda: len(list(d.iterdir())) == 1)
    second.set()
    await _until(lambda: not any(d.iterdir()))
    for op in ops:
        with pytest.raises(git_cli.GitCliTimeoutError):
            await op


@pytest.mark.asyncio
async def test_a_late_success_removes_only_its_own_marker(tmp_path: Path) -> None:
    """An op that timed out and then succeeded leaves the other hung ops' markers.

    An op that timed out and then succeeded proves little about the other
    hung ops on the clone: their markers stay.
    """
    d = tmp_path / "m.hung"
    d.mkdir()
    other = d / "other-1-0"
    other.write_text("")
    release = asyncio.Event()
    op = _cli_op(_held(release, succeeded=True), d)
    await _until(lambda: len(list(d.iterdir())) == 2)
    release.set()  # a success, but after its timeout
    await op
    await _until(lambda: len(list(d.iterdir())) == 1)
    _join_marker_threads()
    assert other.exists()


@pytest.mark.asyncio
async def test_a_stalled_marker_clear_never_delays_the_ops_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stalled clear of the markers never delays the op's result.

    The clear after a success within the timeout runs on the clones' volume,
    which may be stalled: the op's result comes back all the same, and the
    clear finishes once the volume does.
    """
    d = tmp_path / "m.hung"
    d.mkdir()
    (d / "other-1-0").write_text("")
    clear_started, resume_clear = threading.Event(), threading.Event()
    # The real rmtree, given whatever its caller passed.
    real_rmtree = cast("Callable[..., None]", git_fetcher_module.shutil.rmtree)

    def _stalled_rmtree(path: str | os.PathLike[str], *a: Any, **k: Any) -> None:
        clear_started.set()
        resume_clear.wait(60)  # longer than a test may take
        return real_rmtree(path, *a, **k)

    monkeypatch.setattr(git_fetcher_module.shutil, "rmtree", _stalled_rmtree)
    await _cli_op(_answers, d, timeout=_AN_HOUR)
    await _until(clear_started.is_set)
    assert d.exists()  # the op is over, the clear still stalls
    resume_clear.set()
    _join_marker_threads()
    assert not d.exists()


@pytest.mark.asyncio
async def test_a_marker_that_cannot_be_removed_leaves_the_op_s_outcome_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A marker that cannot be removed is logged, and the op returns as it would have.

    The removal failing with a plain OSError on its thread, never the event
    loop: a WARNING, the marker stays, and the op returns as it would have.

    Mutation: removing the op's own marker inline in _HungOpMarker.returned
    runs it on the loop.
    """
    d = tmp_path / "m.hung"
    real_unlink = Path.unlink

    def _unlink(self: Path, *args: Any, **kwargs: Any) -> None:
        if self.parent == d:
            raise OSError(5, "Input/output error")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", _unlink)
    release = asyncio.Event()
    with capture_records() as logs:
        op = _cli_op(_held(release, succeeded=True), d)
        await _until(lambda: d.is_dir() and any(d.iterdir()))  # past its timeout
        release.set()
        result = await op
        _join_marker_threads()

    assert result is None
    assert len(list(d.iterdir())) == 1
    warnings = [r for r in logs.emitted if "hung-op marker" in r["message"]]
    assert [r["level"].name for r in warnings] == ["WARNING"]
    assert warnings[0]["message"].startswith("Could not remove hung-op marker ")
    assert warnings[0]["thread"].name == "opal-git-hung-marker"


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["failed", "timed out"])
async def test_an_op_that_did_not_succeed_in_time_leaves_other_markers(
    tmp_path: Path, how: str
) -> None:
    """Only an op that succeeds within its timeout says the clone works.

    Only an op that succeeds within its timeout says the clone works: one
    that failed, or ran past its timeout without a marker of its own, leaves
    the markers of earlier hangs where they are.

    Mutation: looking for stale markers after every return clears them.
    """
    d = tmp_path / "m.hung"
    d.mkdir()
    earlier = d / "other-host-1-1-0000"
    earlier.write_text("")

    clock = LoopClock()

    async def _op(*, on_gone: OnGone, on_started: Callable[[], None]) -> None:
        on_started()
        if how == "timed out":
            clock.advance(_AN_HOUR)
            await asyncio.sleep(0.01)  # the op's timer, due before, runs first
        on_gone(how == "timed out")

    await _cli_op(_op, d, timeout=_AN_HOUR, mark_when_hung=False)
    _join_marker_threads()

    assert earlier.exists()


def test_a_stalled_marker_write_never_holds_up_process_exit(tmp_path: Path) -> None:
    """A marker write stuck on a stalled volume must not keep a done server process from exiting.

    A marker write stuck on a stalled volume must not keep a server process
    that is done from exiting, or the restart this setting is for never
    happens.
    """
    script = textwrap.dedent(
        """
        import asyncio
        import sys
        import threading
        import time
        from pathlib import Path

        from opal_server.git_fetcher import run_git_cli_op

        write_started = threading.Event()

        def _stalled_touch(self, *a, **k):
            write_started.set()
            threading.Event().wait()

        Path.touch = _stalled_touch

        async def _op(*, on_gone, on_started):
            on_started()
            deadline = time.monotonic() + 30
            while not write_started.is_set():
                assert time.monotonic() < deadline, "the marker write never started"
                await asyncio.sleep(0.01)
            on_gone(False)

        async def main():
            await run_git_cli_op(
                _op,
                timeout=0.05,
                busy_key="exit-0",
                marker_dir=Path(sys.argv[1]),
                mark_when_hung=True,
            )

        asyncio.run(main())
        print("done", flush=True)
        """
    )
    proc = subprocess.run(  # noqa: S603  # this Python, on the test's own script
        [sys.executable, "-c", script, str(tmp_path / "m.hung")],
        capture_output=True,
        text=True,
        timeout=50,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "done" in proc.stdout, proc.stderr


@pytest.mark.asyncio
async def test_a_failed_marker_thread_start_keeps_the_ops_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, warnings_logged: list[str]
) -> None:
    """A housekeeping thread that cannot start leaves the op's outcome as it is.

    At the process's thread limit the housekeeping thread cannot start: the
    op's result and its GitCliTimeoutError stand all the same.
    """
    real_start = threading.Thread.start

    def _start(self: threading.Thread) -> None:
        if self.name == "opal-git-hung-marker":
            msg = "can't start new thread"
            raise RuntimeError(msg)
        return real_start(self)

    monkeypatch.setattr(threading.Thread, "start", _start)
    d = tmp_path / "m.hung"
    d.mkdir()
    (d / "other-1-0").write_text("")
    assert await _cli_op(_answers, d, timeout=_AN_HOUR) is None
    release = asyncio.Event()
    op = _cli_op(_held(release), d)
    await _until(lambda: any("record the hang" in m for m in warnings_logged))
    release.set()
    with pytest.raises(git_cli.GitCliTimeoutError):
        await op
    started = [m for m in warnings_logged if "Could not start a thread to" in m]
    assert len(started) == 2
    # The hang's marker is a file inside d, so pin each path exactly.
    assert any(f"tidy the hung-op markers in {d}: " in m for m in started)
    assert any(f"record the hang of this op in {d}{os.sep}" in m for m in started)


def test_marker_names_differ_across_a_restart_in_place(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same host, same pid, the sequence starting over: still another name."""
    monkeypatch.setattr(git_fetcher_module, "_hung_marker_seq", itertools.count())
    first = git_fetcher_module._hung_marker_name()
    monkeypatch.setattr(git_fetcher_module, "_hung_marker_seq", itertools.count())
    again = git_fetcher_module._hung_marker_name()
    assert first.startswith(f"{HOST}-{os.getpid()}-0-")
    assert first != again


# --- the marker, through a real scope fetch and clone ----------------------------------------


def _origin(tmp_path: Path) -> Path:
    origin = tmp_path / "origin"
    subprocess.run(  # noqa: S603  # the test's own fixed git command
        ["git", "init", "-q", "-b", "main", str(origin)],  # noqa: S607  # the git on PATH
        check=True,
    )
    for args in (
        ["config", "user.email", "t@example.com"],
        ["config", "user.name", "t"],
        ["commit", "-q", "--allow-empty", "-m", "c1"],
    ):
        subprocess.run(  # noqa: S603  # the test's own fixed git command
            ["git", "-C", str(origin), *args],  # noqa: S607  # the git on PATH
            check=True,
        )
    return origin


def _fetcher(tmp_path: Path) -> tuple[GitPolicyFetcher, Path]:
    source = GitPolicyScopeSource(
        source_type="git",
        url=str(_origin(tmp_path)),
        branch="main",
        auth=NoAuthData(auth_type="none"),
    )
    base = tmp_path / "base"
    return GitPolicyFetcher(base, "scope-1", source), GitPolicyFetcher.repo_clone_path(base, source)


def _hold_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str) -> SimpleNamespace:
    """Put a ``git`` first on PATH whose ``command`` (clone or fetch) waits until ``gate`` exists.

    Put a ``git`` first on PATH whose ``command`` (clone or fetch) waits,
    through the SIGTERM of a stop, until ``gate`` exists, then ends; the real
    git runs everything else. ``termed`` is there once a SIGTERM reached it.
    The stop's SIGKILL comes after a grace of an hour.

    The op's timeout counts from once sh is started, and sh's start for
    ``command`` returns only once the held git has made ``trapped``: the
    timeout's SIGTERM finds its trap however long sh and the held git take
    to start (a SIGTERM before it would end the held git, which is then no
    hung op).
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", _AN_HOUR)
    held = SimpleNamespace(
        trapped=tmp_path / "held-trapped",
        termed=tmp_path / "held-termed",
        gate=tmp_path / "held-gate",
    )
    bin_dir = tmp_path / "held-bin"
    bin_dir.mkdir()
    (bin_dir / "git").write_text(
        "#!/bin/sh\n"
        f'case " $* " in *" {command} "*)\n'
        f"  trap ': > \"{held.termed}\"' TERM\n"
        f'  : > "{held.trapped}"\n'
        f'  while [ ! -e "{held.gate}" ]; do /bin/sleep 0.05; done\n'
        "  exit 1;;\n"
        "esac\n"
        f'exec "{shutil.which("git")}" "$@"\n'
    )
    (bin_dir / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    popen = cast("Callable[..., subprocess.Popen[bytes]]", git_cli.subprocess.Popen)

    def _once_trapped(args: Sequence[str], *rest: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
        proc = popen(args, *rest, **kwargs)
        if list(args[:3]) == [git_cli._SH, "-c", git_cli._STATUS_SCRIPT] and (command in args[3:]):
            deadline = time.monotonic() + 30
            while not held.trapped.exists():
                assert time.monotonic() < deadline, "the held git never started"
                time.sleep(0.01)
        return proc

    monkeypatch.setattr(git_cli.subprocess, "Popen", _once_trapped)
    return held


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_a_hung_fetch_marks_its_clone_only_when_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, enabled: bool
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_RECLONE_HUNG_ON_START", enabled)
    fetcher, clone = _fetcher(tmp_path)
    await fetcher.fetch_and_notify_on_changes()  # clones
    held = _hold_git(tmp_path, monkeypatch, "fetch")
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", _AN_HOUR)
    clock = LoopClock()
    sync = asyncio.ensure_future(fetcher.fetch_and_notify_on_changes(force_fetch=True))
    await _until(held.trapped.exists)
    clock.advance(_AN_HOUR)
    await _until(held.termed.exists)  # timed out, and being stopped
    _join_marker_threads()
    assert bool(_markers(clone)) is enabled
    held.gate.touch()
    async with asyncio.timeout(30):
        await sync
    await _until(lambda: not _markers(clone))


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_a_hung_clone_marks_its_clone_path_only_when_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, enabled: bool
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_RECLONE_HUNG_ON_START", enabled)
    fetcher, clone = _fetcher(tmp_path)
    held = _hold_git(tmp_path, monkeypatch, "clone")
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", _AN_HOUR)
    clock = LoopClock()
    sync = asyncio.ensure_future(fetcher.fetch_and_notify_on_changes())
    await _until(held.trapped.exists)
    clock.advance(_AN_HOUR)
    await _until(held.termed.exists)  # the clone timed out, and is being stopped
    _join_marker_threads()
    assert bool(_markers(clone)) is enabled
    held.gate.touch()
    async with asyncio.timeout(30):
        await sync
    await _until(lambda: not _markers(clone))


@pytest.mark.asyncio
@pytest.mark.usefixtures("on")
async def test_a_later_successful_fetch_clears_a_marker_from_another_process(
    tmp_path: Path,
) -> None:
    """A later successful fetch clears a marker another process left.

    The process whose op hung died (a worker recycled, say): the marker it
    left must not outlive the next good fetch.
    """
    fetcher, clone = _fetcher(tmp_path)
    await fetcher.fetch_and_notify_on_changes()  # clones
    _mark(clone, host="other-host")
    _mark(clone)
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    await _until(lambda: not hung_marker_dir(clone).exists())  # cleared on its own thread


@pytest.mark.asyncio
@pytest.mark.usefixtures("on")
async def test_a_successful_clone_clears_leftover_markers(tmp_path: Path) -> None:
    fetcher, clone = _fetcher(tmp_path)
    _mark(clone)
    await fetcher.fetch_and_notify_on_changes()  # clones
    await _until(lambda: not hung_marker_dir(clone).exists())  # cleared on its own thread


@pytest.mark.asyncio
async def test_markers_are_cleared_even_with_the_setting_off(tmp_path: Path) -> None:
    """Markers left while the setting was on must not outlive a good fetch made while it is off.

    Markers left while it was on must not outlive a good fetch made while it
    is off, or turning it on again deletes a healthy clone.
    """
    fetcher, clone = _fetcher(tmp_path)
    await fetcher.fetch_and_notify_on_changes()  # clones
    _mark(clone)
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    await _until(lambda: not hung_marker_dir(clone).exists())  # cleared on its own thread


def _other_markers_gone_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """os.unlink as when other processes' ops return meanwhile.

    By the first marker a removal gets to, the other markers, which it has
    listed, are gone.
    """
    real_unlink = os.unlink
    first: list[str] = []

    def _unlink(path: str, *, dir_fd: int | None = None) -> None:
        name = Path(path).name
        if name.startswith("op-") and not first:
            first.append(name)
            if dir_fd is None:
                for other in Path(path).parent.iterdir():
                    if other.name.startswith("op-") and other.name != name:
                        real_unlink(other)
            else:
                with os.scandir(dir_fd) as entries:
                    others = [entry.name for entry in entries]
                for other_name in others:
                    if other_name.startswith("op-") and other_name != name:
                        real_unlink(other_name, dir_fd=dir_fd)
        real_unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", _unlink)


def test_clear_hung_markers_removes_all_when_an_entry_vanishes_mid_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, warnings_logged: list[str]
) -> None:
    """An entry that vanishes mid-walk leaves the markers removed all the same, quietly.

    Another process's op returning removes its own marker while this walk
    has it listed: the markers go all the same, quietly.
    """
    clone = _clone_dir(tmp_path, _sid(1), hung=True)
    markers = hung_marker_dir(clone)
    for i in range(3):
        (markers / f"op-{i}").write_text("x")
    _other_markers_gone_first(monkeypatch)

    clear_hung_markers(markers)

    assert not markers.exists()
    assert warnings_logged == []


def test_clear_hung_markers_warns_when_rmtree_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, warnings_logged: list[str]
) -> None:
    clone = _clone_dir(tmp_path, _sid(1), hung=True)
    calls: list[str | os.PathLike[str]] = []

    def _denied(path: str | os.PathLike[str], *_a: Any, **_k: Any) -> Never:
        calls.append(path)
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(git_fetcher_module.shutil, "rmtree", _denied)
    clear_hung_markers(hung_marker_dir(clone))
    assert len(calls) == 1  # one attempt, no retry
    assert any("Could not remove hung-op markers" in m for m in warnings_logged)


def test_clear_hung_markers_on_a_dir_already_gone_is_quiet(
    tmp_path: Path, warnings_logged: list[str]
) -> None:
    """Another process removed it first: nothing to do, nothing to warn."""
    clear_hung_markers(tmp_path / "gone.hung")
    assert warnings_logged == []


# --- the start-time sweep ------------------------------------------------------------------


@pytest.mark.usefixtures("on")
def test_deletes_only_marked_clones(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    monkeypatch.setattr(
        git_fetcher_module.metrics, "increment", lambda name, *_a, **_k: seen.append(name)
    )
    hung = _clone_dir(tmp_path, _sid(1, 0), hung=True)
    healthy = _clone_dir(tmp_path, _sid(1, 1))
    assert reclone_hung_scope_clones(tmp_path, None) == 1
    assert not hung.exists()
    assert not hung_marker_dir(hung).exists()
    assert healthy.exists()
    assert seen == ["opal_server.scopes.hung_clone_recloned"]
    # The repack lock is free again: the master must not carry it across fork.
    fd = os.open(_root(tmp_path), os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)


@pytest.mark.usefixtures("on")
def test_any_markers_count_whoever_wrote_them(tmp_path: Path) -> None:
    """A marker counts whoever wrote it, the previous pod on a reused volume too.

    Sharing BASE_DIR between running servers is not supported, so a marker
    left by the previous pod on a reused volume counts too.
    """
    clone = _clone_dir(tmp_path, _sid(1))
    _mark(clone, host="previous-pod")
    assert reclone_hung_scope_clones(tmp_path, None) == 1
    assert not clone.exists()
    assert not hung_marker_dir(clone).exists()


@pytest.mark.usefixtures("on")
def test_an_empty_marker_dir_is_just_removed(tmp_path: Path) -> None:
    clone = _clone_dir(tmp_path, _sid(1))
    hung_marker_dir(clone).mkdir()
    assert reclone_hung_scope_clones(tmp_path, None) == 0
    assert clone.exists()
    assert not hung_marker_dir(clone).exists()


@pytest.mark.usefixtures("on")
def test_a_marker_without_its_clone_is_just_removed(tmp_path: Path) -> None:
    """A scope deleted since: no orphan clone comes back."""
    _mark(_root(tmp_path) / _sid(1))
    assert reclone_hung_scope_clones(tmp_path, None) == 0
    assert list(_root(tmp_path).iterdir()) == []


@pytest.mark.usefixtures("on")
def test_markers_of_a_symlinked_clone_never_delete_it(tmp_path: Path) -> None:
    target = _clone_dir(tmp_path, "elsewhere")
    link = _root(tmp_path) / _sid(2)
    link.symlink_to(target, target_is_directory=True)
    _mark(link)
    assert reclone_hung_scope_clones(tmp_path, None) == 0
    assert target.exists()
    assert link.exists()
    assert _markers(link)  # kept: a clone it cannot delete keeps its markers


@pytest.mark.usefixtures("on")
def test_a_marker_dir_that_is_a_symlink_is_ignored(tmp_path: Path) -> None:
    clone = _clone_dir(tmp_path, _sid(1))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "planted-1-0").write_text("")
    hung_marker_dir(clone).symlink_to(elsewhere, target_is_directory=True)
    assert reclone_hung_scope_clones(tmp_path, None) == 0
    assert clone.exists()
    assert (elsewhere / "planted-1-0").exists()


@pytest.mark.parametrize(
    ("enabled", "name"),
    [
        pytest.param(True, "not-a-source-id", id="on-not-a-source-id"),
        pytest.param(True, _sid(3) + "\n", id="on-trailing-newline"),
        pytest.param(False, "not-a-source-id", id="off-not-a-source-id"),
    ],
)
def test_a_marker_of_a_name_that_is_not_a_source_id_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, enabled: bool, name: str
) -> None:
    """Only <source id>.hung is a marker dir, the setting on or off.

    Only <source id>.hung is a marker dir, the setting on or off: purge.py's
    rmtree audit relies on it.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_RECLONE_HUNG_ON_START", enabled)
    clone = _clone_dir(tmp_path, name, hung=True)
    assert reclone_hung_scope_clones(tmp_path, None) == 0
    assert clone.exists()
    assert _markers(clone)


@pytest.mark.usefixtures("on")
def test_a_file_where_the_marker_dir_would_be_is_ignored(tmp_path: Path) -> None:
    clone = _clone_dir(tmp_path, _sid(4))
    as_file = _root(tmp_path) / f"{_sid(4)}.hung"
    as_file.write_text("")
    assert reclone_hung_scope_clones(tmp_path, None) == 0
    assert clone.exists()
    assert as_file.exists()


@pytest.mark.usefixtures("on")
def test_a_clone_that_cannot_be_statted_is_logged_not_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, warnings_logged: list[str]
) -> None:
    """A raise here would stop the gunicorn master from starting."""
    clone = _clone_dir(tmp_path, _sid(1), hung=True)
    real = Path.is_symlink

    def _eio(self: Path) -> bool:
        if self == clone:
            raise OSError(5, "Input/output error", str(self))
        return real(self)

    monkeypatch.setattr(Path, "is_symlink", _eio)
    assert reclone_hung_scope_clones(tmp_path, None) == 0
    assert clone.exists()
    assert _markers(clone)
    assert any("Could not delete hung scope clone" in m for m in warnings_logged)


@pytest.mark.usefixtures("on")
def test_missing_root_is_a_new_pod(tmp_path: Path) -> None:
    assert reclone_hung_scope_clones(tmp_path / "nowhere", None) == 0


@pytest.mark.usefixtures("on")
def test_does_nothing_while_a_repack_holds_the_lock(tmp_path: Path) -> None:
    hung = _clone_dir(tmp_path, _sid(1), hung=True)
    fd = os.open(_root(tmp_path), os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert reclone_hung_scope_clones(tmp_path, None) == 0
        assert hung.exists()
        assert _markers(hung)
    finally:
        os.close(fd)


@pytest.mark.usefixtures("on")
def test_a_failed_delete_keeps_the_marker_for_the_next_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stuck = _clone_dir(tmp_path, _sid(1, 0), hung=True)
    other = _clone_dir(tmp_path, _sid(1, 1), hung=True)
    # The real rmtree, given whatever its caller passed.
    real = cast("Callable[..., None]", git_fetcher_module.shutil.rmtree)

    def _rmtree(path: str | os.PathLike[str], *a: Any, **k: Any) -> None:
        if Path(path) == stuck:
            raise PermissionError(13, "Permission denied", str(path))
        return real(path, *a, **k)

    monkeypatch.setattr(git_fetcher_module.shutil, "rmtree", _rmtree)
    assert reclone_hung_scope_clones(tmp_path, None) == 1
    assert stuck.exists()
    assert _markers(stuck)
    assert not other.exists()
    assert not hung_marker_dir(other).exists()


@pytest.mark.usefixtures("on")
def test_an_unlistable_root_is_logged_not_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clone_dir(tmp_path, _sid(1), hung=True)

    def _denied(path: str | os.PathLike[str]) -> Never:
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(git_fetcher_module.os, "scandir", _denied)
    assert reclone_hung_scope_clones(tmp_path, None) == 0


def test_with_the_setting_off_a_start_removes_every_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Off by default: the markers go, every clone stays, and the repack lock is never taken."""
    hung = _clone_dir(tmp_path, _sid(1), hung=True)
    _mark(_root(tmp_path) / _sid(2))  # a deleted scope's

    def _no_disk(*_a: Any, **_k: Any) -> Never:
        msg = "disabled: must not take the lock to delete clones"
        raise AssertionError(msg)

    monkeypatch.setattr(git_fetcher_module, "_take_repack_lock", _no_disk)
    assert opal_server_config.SCOPES_GIT_RECLONE_HUNG_ON_START is False
    assert reclone_hung_scope_clones(tmp_path, None) == 0
    assert hung.exists()  # never deleted with the setting off
    assert not hung_marker_dir(hung).exists()
    assert not hung_marker_dir(_root(tmp_path) / _sid(2)).exists()


@pytest.mark.usefixtures("on")
def test_a_partly_deleted_clone_keeps_its_markers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clone = _clone_dir(tmp_path, _sid(1), hung=True)

    def _vanishing_entry(path: str | os.PathLike[str], *_a: Any, **_k: Any) -> Never:
        raise FileNotFoundError(2, "No such file", str(Path(path) / ".git" / "x"))

    monkeypatch.setattr(git_fetcher_module.shutil, "rmtree", _vanishing_entry)
    assert reclone_hung_scope_clones(tmp_path, None) == 0
    assert clone.exists()
    assert _markers(clone)


@pytest.mark.usefixtures("on")
def test_a_non_positive_fetch_timeout_is_warned_about(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, warnings_logged: list[str]
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 0)
    _clone_dir(tmp_path, _sid(1), hung=True)
    assert reclone_hung_scope_clones(tmp_path, None) == 1  # still acts on what it finds
    assert any("is not positive" in m for m in warnings_logged)


# --- the provider-wide guard ------------------------------------------------------------


@pytest.mark.usefixtures("on")
def test_one_repo_hung_across_its_shards_is_recloned(tmp_path: Path) -> None:
    """A single big repository on 3 shards, among other healthy repositories."""
    for shard in range(3):
        _clone_dir(tmp_path, _sid(1, shard), hung=True)
    for n in range(2, 4):
        _clone_dir(tmp_path, _sid(n))
    # 1 of 3 repositories; counted per shard it would be 3 of 5, an outage.
    assert reclone_hung_scope_clones(tmp_path, None) == 3


@pytest.mark.usefixtures("on")
def test_a_provider_wide_hang_keeps_every_clone(tmp_path: Path) -> None:
    """Most repositories hung at once: likely the provider, keep stale policy."""
    for n in (1, 2, 3):
        _clone_dir(tmp_path, _sid(n), hung=True)
    healthy = _clone_dir(tmp_path, _sid(4))
    assert reclone_hung_scope_clones(tmp_path, None) == 0
    for n in (1, 2, 3):
        clone = _root(tmp_path) / _sid(n)
        assert clone.exists()
        assert _markers(clone)
    assert healthy.exists()


@pytest.mark.parametrize(
    ("hung", "total", "recloned"),
    [
        (2, 4, 0),  # both comparisons at equality: an outage
        (2, 3, 0),
        (2, 5, 2),  # under half: two repositories of their own
    ],
)
@pytest.mark.usefixtures("on")
def test_the_provider_wide_guard_boundaries(
    tmp_path: Path, hung: int, total: int, recloned: int
) -> None:
    for n in range(total):
        _clone_dir(tmp_path, _sid(n), hung=n < hung)
    assert reclone_hung_scope_clones(tmp_path, None) == recloned


@pytest.mark.usefixtures("on")
def test_clones_no_scope_uses_do_not_dilute_the_guard(tmp_path: Path) -> None:
    """Clones no scope uses do not dilute the provider-wide guard.

    Two live repositories hung by an outage, beside three leftover dirs of
    repointed scopes: still an outage, both clones kept.
    """
    live = {_sid(1), _sid(2)}
    for s in live:
        _clone_dir(tmp_path, s, hung=True)
    for n in (3, 4, 5):
        _clone_dir(tmp_path, _sid(n))
    assert reclone_hung_scope_clones(tmp_path, live) == 0
    assert all((_root(tmp_path) / s).exists() for s in live)


@pytest.mark.usefixtures("on")
def test_hung_clones_no_scope_uses_are_deleted_but_never_count(tmp_path: Path) -> None:
    """Hung clones no scope uses are deleted, but never count towards an outage.

    Over every dir, 3 hung of 6 would read as an outage; over the live ones
    it is 1 of 4, so all three hung clones go.
    """
    live = {_sid(n) for n in (1, 2, 3, 4)}
    _clone_dir(tmp_path, _sid(1), hung=True)
    for n in (2, 3, 4):
        _clone_dir(tmp_path, _sid(n))
    for n in (5, 6):
        _clone_dir(tmp_path, _sid(n), hung=True)
    assert reclone_hung_scope_clones(tmp_path, live) == 3


@pytest.mark.usefixtures("on")
def test_hung_leftovers_beside_healthy_live_clones_are_deleted(tmp_path: Path) -> None:
    live = {_sid(1), _sid(2)}
    for s in live:
        _clone_dir(tmp_path, s)
    leftovers = [_clone_dir(tmp_path, _sid(n), hung=True) for n in (5, 6)]
    assert reclone_hung_scope_clones(tmp_path, live) == 2
    for c in leftovers:
        assert not c.exists()
        assert not hung_marker_dir(c).exists()
    assert all((_root(tmp_path) / s).exists() for s in live)


@pytest.mark.usefixtures("on")
def test_live_sources_without_a_clone_do_not_dilute_the_guard(tmp_path: Path) -> None:
    """Five live sources, two cloned, both hung: an outage, counted from the clones on disk."""
    live = {_sid(n) for n in range(1, 6)}
    for n in (1, 2):
        _clone_dir(tmp_path, _sid(n), hung=True)
    assert reclone_hung_scope_clones(tmp_path, live) == 0


@pytest.mark.parametrize("live", [set(), {_sid(99)}])
@pytest.mark.usefixtures("on")
def test_no_live_clone_on_disk_keeps_every_hung_clone(
    tmp_path: Path, live: set[str], warnings_logged: list[str]
) -> None:
    """An empty scope list must not turn the provider-wide guard off.

    An empty scope list (a store being repopulated, say) must not turn the
    guard off: a scope that comes back during an outage still has its clone.
    """
    for n in (1, 2, 3):
        _clone_dir(tmp_path, _sid(n), hung=True)
    assert reclone_hung_scope_clones(tmp_path, live) == 0
    assert all((_root(tmp_path) / _sid(n)).exists() for n in (1, 2, 3))
    assert any("none is a clone of a current scope" in m for m in warnings_logged)


# --- clones readiness waits for (SCOPES_READY_REQUIRED_REPOS) -------------------------------

_REQUIRED_URL = "git@git.example:org/root.git"


def _source_id(source: object) -> str:
    """The source id of a stand-in for a GitPolicyScopeSource, with its url, branch and auth."""
    return GitPolicyFetcher.source_id(cast("GitPolicyScopeSource", source))


def _required_sid(shard: int = 0) -> str:
    return f"{hashlib.sha256(_REQUIRED_URL.encode()).hexdigest()}-{shard}"


@pytest.fixture
def required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [_REQUIRED_URL])


@pytest.mark.usefixtures("on", "required")
def test_a_landed_hung_clone_of_a_required_repo_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, warnings_logged: list[str]
) -> None:
    """A landed hung clone of a required repository is kept.

    Deleted, the clone would keep the server from Ready until a fresh clone
    of that repository lands; kept, it serves its last fetched policy.
    """
    seen: list[str] = []
    monkeypatch.setattr(
        git_fetcher_module.metrics, "increment", lambda name, *_a, **_k: seen.append(name)
    )
    kept = _clone_dir(tmp_path, _required_sid(), hung=True)
    other = _clone_dir(tmp_path, _sid(2), hung=True)
    for n in (3, 4, 5):
        _clone_dir(tmp_path, _sid(n))

    assert reclone_hung_scope_clones(tmp_path, None) == 1
    assert kept.exists()
    assert _markers(kept)
    assert not other.exists()
    assert sorted(seen) == [
        "opal_server.scopes.hung_clone_kept",
        "opal_server.scopes.hung_clone_recloned",
    ]
    assert any(_required_sid() in m and "SCOPES_READY_REQUIRED_REPOS" in m for m in warnings_logged)


@pytest.mark.usefixtures("on", "required")
def test_every_landed_shard_of_a_required_repo_is_kept(tmp_path: Path) -> None:
    shards = [_clone_dir(tmp_path, _required_sid(i), hung=True) for i in range(3)]
    for n in (3, 4, 5):
        _clone_dir(tmp_path, _sid(n))
    assert reclone_hung_scope_clones(tmp_path, None) == 0
    assert all(s.exists() for s in shards)


@pytest.mark.usefixtures("on", "required")
def test_a_hung_clone_of_a_required_repo_that_never_landed_is_deleted(tmp_path: Path) -> None:
    """It holds no policy to keep, and readiness waits for it anyway."""
    clone = _root(tmp_path) / _required_sid()
    pygit2.init_repository(str(clone))
    (clone / ".git" / "FETCH_HEAD").write_text("")
    _mark(clone)
    assert reclone_hung_scope_clones(tmp_path, None) == 1
    assert not clone.exists()


@pytest.mark.usefixtures("on", "required")
def test_a_landed_hung_clone_a_required_repos_scope_uses_is_kept(tmp_path: Path) -> None:
    """A landed hung clone that a required repository's scope uses is kept.

    A scope with credentials has a clone of its own, whose id the URL alone
    does not give (SCOPES_GIT_CLONE_PER_CREDENTIALS): the preload passes the
    stored scopes' clones of the required repositories.

    Mutation: matching the required clones by the URL's hash alone deletes it.
    """
    with_token = SimpleNamespace(
        url=_REQUIRED_URL,
        branch="main",
        auth=GitHubTokenAuthData(auth_type="github_token", token="t" * 40),
    )
    sid = _source_id(with_token)
    assert sid != _required_sid()
    kept = _clone_dir(tmp_path, sid, hung=True)
    for n in (3, 4, 5):
        _clone_dir(tmp_path, _sid(n))
    assert reclone_hung_scope_clones(tmp_path, None, {sid}) == 0
    assert kept.exists()

    assert reclone_hung_scope_clones(tmp_path, None) == 1
    assert not kept.exists()


@pytest.mark.usefixtures("on")
def test_without_required_repos_a_hung_clone_of_that_repo_is_deleted(tmp_path: Path) -> None:
    clone = _clone_dir(tmp_path, _required_sid(), hung=True)
    assert reclone_hung_scope_clones(tmp_path, None) == 1
    assert not clone.exists()


# --- the preload wiring ---------------------------------------------------------------------


class _PreloadState(TypedDict):
    """What the preload fixture's stand-ins saw and did, and what they answer."""

    events: list[str]
    sync: Callable[[], object] | None
    scopes: list[SimpleNamespace]
    live: list[AbstractSet[str] | None]
    loops: list[asyncio.AbstractEventLoop]
    reads: int
    required: list[AbstractSet[str]]
    run: Callable[[], None]


@pytest.fixture
def preload(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, no_redis: None) -> _PreloadState:
    del no_redis  # requested for its setup only
    state: _PreloadState = {
        "events": [],
        "sync": None,
        "scopes": [],
        "live": [],
        "loops": [],
        "reads": 0,
        "required": [],
        "run": task_module.ScopesPolicyWatcherTask.preload_scopes,
    }
    monkeypatch.setattr(opal_common_logger, "_logs_configured", True)
    monkeypatch.setattr(task_module, "configure_server_metrics", lambda: None)

    class _Scopes:
        def __init__(self, _db: object) -> None:
            pass

        async def all(self) -> list[SimpleNamespace]:
            state["reads"] += 1
            state["loops"].append(asyncio.get_running_loop())
            return state["scopes"]

    monkeypatch.setattr(task_module, "ScopeRepository", _Scopes)

    class _Service:
        def __init__(self, *a: Any, **k: Any) -> None:
            pass

        async def sync_scopes(self, *_a: Any, **_k: Any) -> None:
            state["loops"].append(asyncio.get_running_loop())
            state["events"].append("sync_scopes")
            sync = state["sync"]
            if sync:
                sync()

    real = task_module.reclone_hung_scope_clones

    def _sweep(
        base_dir: Path,
        live_source_ids: AbstractSet[str] | None,
        required_source_ids: AbstractSet[str] = frozenset(),
    ) -> int:
        state["events"].append("sweep")
        state["live"].append(live_source_ids)
        state["required"].append(required_source_ids)
        return real(base_dir, live_source_ids, required_source_ids)

    monkeypatch.setattr(task_module, "ScopesService", _Service)
    monkeypatch.setattr(task_module, "reclone_hung_scope_clones", _sweep)
    monkeypatch.setattr(task_module, "drain_git_ops", lambda _timeout: True)
    monkeypatch.setattr(task_module, "shutdown_git_executor", lambda: None)
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    return state


@pytest.mark.usefixtures("on")
def test_preload_end_to_end(tmp_path: Path, preload: _PreloadState) -> None:
    policies = [
        SimpleNamespace(url=f"https://example.com/{n}.git", branch="main", auth=None)
        for n in (1, 2)
    ]
    preload["scopes"] = [SimpleNamespace(policy=p) for p in policies]
    hung, healthy = (
        _clone_dir(tmp_path, _source_id(p), hung=h)
        for p, h in zip(policies, (True, False), strict=False)
    )
    at_sync: dict[str, bool] = {}
    preload["sync"] = lambda: at_sync.update(hung=hung.exists(), healthy=healthy.exists())
    preload["run"]()
    assert at_sync == {"hung": False, "healthy": True}


def test_no_preload_when_scopes_are_off(
    preload: _PreloadState, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES", False)
    preload["run"]()
    assert preload["events"] == []


@pytest.mark.usefixtures("on")
def test_preload_reads_the_scopes_and_syncs_in_one_event_loop(preload: _PreloadState) -> None:
    """The preload reads the scopes and syncs them in one event loop.

    The Redis client binds its connections to the loop that first uses
    them: reading the scopes in one asyncio.run and syncing in another fails
    at a real start.
    """
    preload["run"]()
    first, second = preload["loops"]
    assert first is second


def test_preload_reads_no_scopes_with_the_setting_off(preload: _PreloadState) -> None:
    preload["run"]()
    assert preload["live"] == [None]
    assert preload["reads"] == 0  # the sync stub reads none either


@pytest.mark.usefixtures("on")
def test_preload_passes_the_stored_scopes_clones_of_required_repos(
    preload: _PreloadState, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        opal_server_config, "SCOPES_READY_REQUIRED_REPOS", ["https://example.com/r.git"]
    )
    required = SimpleNamespace(
        url="https://example.com/r.git",
        branch="main",
        auth=GitHubTokenAuthData(auth_type="github_token", token="t" * 40),
    )
    other = SimpleNamespace(url="https://example.com/o.git", branch="main", auth=None)
    preload["scopes"] = [SimpleNamespace(policy=p) for p in (required, other)]
    preload["run"]()
    assert preload["required"] == [{_source_id(required)}]


@pytest.mark.usefixtures("on")
def test_preload_counts_only_the_scopes_sources(preload: _PreloadState) -> None:
    policy = SimpleNamespace(url="https://example.com/r.git", branch="main", auth=None)
    preload["scopes"] = [SimpleNamespace(policy=policy)]
    preload["run"]()
    assert preload["live"] == [{_source_id(policy)}]
