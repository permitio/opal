"""The INFO lines of the scope git changes, kept until 0.10 runs in production.

One line per event, never per request: the settings at the pre-fork
preload, the preload's time and the close of its Redis client, each
fetch a sync pass makes, and each stop of a git that ran past its time.
A source's URL appears only redacted.
"""

import asyncio
import datetime as dt
import os
import shutil
import signal
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Literal, Never, cast

import opal_common.logger as opal_common_logger
import opal_server.scopes.task as task_module
import pytest
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import capture_records
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_server import git_fetcher
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes.service import ScopesService
from opal_server.tests.scope_fakes import NullPubSub as _PubSub
from opal_server.tests.scope_fakes import ScopeStore as _Scopes

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from fastapi_websocket_pubsub import PubSubEndpoint
    from opal_common.tests.log_capture import CapturedRecords
    from opal_server.scopes.scope_repository import ScopeRepository
    from opal_server.tests.conftest import GitHttpServer, GitOrigin

_needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
_TOKEN = "s3cr3t-token-value"


def _scope(scope_id: str, url: str, branch: str) -> Scope:
    return Scope(
        scope_id=scope_id,
        policy=GitPolicyScopeSource(source_type="git", url=url, branch=branch, auth=NoAuthData()),
    )


def _service(base_dir: Path, scopes: list[Scope]) -> ScopesService:
    return ScopesService(
        base_dir=base_dir,
        scopes=cast("ScopeRepository", _Scopes(scopes)),
        pubsub_endpoint=cast("PubSubEndpoint", _PubSub()),
    )


def _info(logs: CapturedRecords, starting_with: str) -> list[str]:
    return [
        r["message"]
        for r in logs.emitted
        if r["level"].name == "INFO" and r["message"].startswith(starting_with)
    ]


@pytest.fixture(autouse=True)
def _fresh_fetcher_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_REPACK_PACK_LIMIT", 0)
    monkeypatch.setattr(git_fetcher, "_repacks_due", {})
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()
    yield
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()


# --- each fetch of a sync pass -------------------------------------------------


async def _pass_over(
    base_dir: Path, url: str, branches: list[str], waiting: dict[str, int] | None = None
) -> CapturedRecords:
    """What a clone of ``url``, a fetch by its refresh, then a sync pass logged.

    A clone of ``url`` made by one scope's sync, a fetch by its refresh,
    then a sync pass over a scope on each of ``branches``, with ``waiting``
    (branch -> syncs) in the clone's batch when it starts; what they logged.
    """
    scopes = [_scope(f"s-{i}", url, b) for i, b in enumerate(branches)]
    svc = _service(base_dir, scopes)
    with capture_records() as logs:
        await svc.sync_scope(scope_id="s-0")
        await svc.sync_scope(scope_id="s-0", force_fetch=True)
        if waiting is not None and waiting:
            source_id = GitPolicyFetcher.source_id(scopes[0].policy)
            GitPolicyFetcher.pending_branches[source_id] = dict(waiting)
        await svc.sync_scopes(run_due_repacks=False)
    return logs


@_needs_git
@pytest.mark.asyncio
async def test_a_pass_fetch_logs_its_source_and_the_branches_it_asks_for(
    git_http: GitHttpServer, make_origin: Callable[[Path], GitOrigin], tmp_path: Path
) -> None:
    """A pass's fetch logs one line, naming its source redacted and the branches it asks for.

    With a token in the source URL: one line for the clone's one fetch of
    the pass, naming the source redacted and the two branches by name, and
    none for the clone or the refresh's fetch before the pass.

    Mutation: logging the URL as given puts the token in the line; logging
    every sync's fetch logs two lines.
    """
    make_origin(git_http.root / "repo.git")
    url = git_http.url("repo.git").replace("http://", f"http://oauth2:{_TOKEN}@")
    base_dir = tmp_path / "base"
    source_id = GitPolicyFetcher.source_id(_scope("s", url, "master").policy)

    logs = await _pass_over(base_dir, url, ["master", "dev"])

    redacted = url.replace(f"oauth2:{_TOKEN}@", "***@")
    assert _info(logs, "Sync pass fetching") == [
        (
            f"Sync pass fetching {redacted} ({source_id}): 2 branches by name, with 0 "
            "syncs from the clone's batch"
        )
    ]
    assert not [r for r in logs.emitted if _TOKEN in r["message"]]


@_needs_git
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("most", "asked"),
    [
        (0, "every branch (OPAL_SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES=0)"),
        (
            1,
            "every branch (2 tracked, OPAL_SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES=1)",
        ),
    ],
    ids=["narrow-off", "over-the-cap"],
)
async def test_a_pass_fetch_of_every_branch_says_why(
    git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, most: int, asked: str
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES", most)
    source_id = GitPolicyFetcher.source_id(_scope("s", git_origin.url, "master").policy)

    logs = await _pass_over(tmp_path / "base", git_origin.url, ["master", "dev"])

    assert _info(logs, "Sync pass fetching") == [
        (
            f"Sync pass fetching {git_origin.url} ({source_id}): {asked}, with 0 "
            "syncs from the clone's batch"
        )
    ]


@_needs_git
@pytest.mark.asyncio
async def test_a_pass_fetch_counts_the_syncs_of_the_batch_it_takes(
    git_origin: GitOrigin, tmp_path: Path
) -> None:
    """Three refreshes waiting for the clone, two of them on one branch: the fetch names three.

    Three refreshes waiting for the clone, two of them on one branch: the
    pass's fetch names three syncs.

    Mutation: counting the batch's branches says two.
    """
    source_id = GitPolicyFetcher.source_id(_scope("s", git_origin.url, "master").policy)

    logs = await _pass_over(
        tmp_path / "base", git_origin.url, ["master"], waiting={"dev": 2, "master": 1}
    )

    assert _info(logs, "Sync pass fetching") == [
        (
            f"Sync pass fetching {git_origin.url} ({source_id}): 2 branches by name, "
            "with 3 syncs from the clone's batch"
        )
    ]


@_needs_git
@pytest.mark.asyncio
async def test_a_pass_fetch_with_no_branch_that_can_be_a_ref_says_so(
    git_origin: GitOrigin, tmp_path: Path
) -> None:
    """With no branch that can be a ref, the pass fetches every branch and says why.

    Every scope of the clone on a branch that cannot be a ref: the pass
    fetches every branch, and the line does not blame the cap.

    Mutation: counting the names before the ref check reads "2 tracked".
    """
    source_id = GitPolicyFetcher.source_id(_scope("s", git_origin.url, "x~1").policy)

    logs = await _pass_over(tmp_path / "base", git_origin.url, ["x~1", "y~2"])

    assert _info(logs, "Sync pass fetching") == [
        (
            f"Sync pass fetching {git_origin.url} ({source_id}): every branch (no "
            "tracked branch can be a ref), with 0 syncs from the clone's batch"
        )
    ]


# --- each fetch a policy request waits for --------------------------------------


@_needs_git
@pytest.mark.asyncio
async def test_a_cold_start_fetch_logs_its_source_once(
    git_http: GitHttpServer, make_origin: Callable[[Path], GitOrigin], tmp_path: Path
) -> None:
    """The fetch a policy request waits for logs its source once.

    The sync a policy request waits for (fresh_within): one line when it
    fetches, naming the source redacted, and none when a fetch of the branch
    that started after it was asked for stands in for it, nor for the clone or
    a plain refresh.

    Mutation: logging only the fetches of a pass logs none for it.
    """
    make_origin(git_http.root / "repo.git")
    url = git_http.url("repo.git").replace("http://", f"http://oauth2:{_TOKEN}@")
    scope = _scope("s-0", url, "master")
    source_id = GitPolicyFetcher.source_id(scope.policy)
    svc = _service(tmp_path / "base", [scope])

    with capture_records() as logs:
        await svc.sync_scope(scope_id="s-0")
        asked = dt.datetime.now()  # noqa: DTZ005  # the fetcher compares it with its own naive now()
        await svc.sync_scope(scope_id="s-0", force_fetch=True)
        await svc.sync_scope(scope_id="s-0", force_fetch=True, req_time=asked, fresh_within=55.0)
        await svc.sync_scope(scope_id="s-0", force_fetch=True, fresh_within=0.01)

    redacted = url.replace(f"oauth2:{_TOKEN}@", "***@")
    assert _info(logs, "Cold-start fetching") == [
        (
            f"Cold-start fetching {redacted} ({source_id}) for a waiting policy "
            "request: 1 branches by name, with 1 syncs from the clone's batch"
        )
    ]
    assert _info(logs, "Sync pass fetching") == []
    assert not [r for r in logs.emitted if _TOKEN in r["message"]]


# --- the settings, the preload's time and its Redis client -----------------------


@pytest.fixture
def preload(
    monkeypatch: pytest.MonkeyPatch, preload_sandbox: None, no_redis: None
) -> Callable[[], None]:
    """preload_scopes() with no scopes, logging already configured, and SCOPES on.

    Logging is already configured as scripts/gunicorn_conf.py leaves it.
    """
    del preload_sandbox, no_redis  # requested for their setup only
    monkeypatch.setattr(opal_common_logger, "_logs_configured", True)
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    return task_module.ScopesPolicyWatcherTask.preload_scopes


_SETTINGS_LINE = (
    "Scope git settings: git command-line fetches, fetch timeout 60s, "
    "clone timeout 900s, kill grace 7s, a fetch asks for up to 250 branches "
    "by name, one clone per repository, SSH host keys "
)


@_needs_git
@pytest.mark.parametrize(
    ("known_hosts", "line"),
    [
        (None, _SETTINGS_LINE + "trusted on first use"),
        ("known", _SETTINGS_LINE + "checked against {known}"),
    ],
    ids=["trust-on-first-use", "strict"],
)
def test_the_preload_logs_the_scope_git_settings_once(
    preload: Callable[[], None],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    known_hosts: Literal["known"] | None,
    line: str,
) -> None:
    known = tmp_path / "known_hosts"
    known.write_text("")
    monkeypatch.setattr(
        opal_server_config,
        "SCOPES_GIT_SSH_KNOWN_HOSTS",
        str(known) if known_hosts else None,
    )
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 60.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", 900.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 7.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES", 250)

    with capture_records() as logs:
        preload()

    assert _info(logs, "Scope git settings") == [line.format(known=known)]


def test_with_narrow_fetches_off_the_settings_line_says_every_branch(
    preload: Callable[[], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    if shutil.which("git") is None:
        pytest.skip("needs git")
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES", 0)

    with capture_records() as logs:
        preload()

    [line] = _info(logs, "Scope git settings")
    assert "a fetch asks for every branch (narrow off)" in line


def test_a_timeout_of_0_reads_none_in_the_settings_line(
    preload: Callable[[], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """0 is no limit for SCOPES_GIT_FETCH_TIMEOUT and so for the clone timeout it defaults from."""
    if shutil.which("git") is None:
        pytest.skip("needs git")
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 0.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", None)

    with capture_records() as logs:
        preload()

    [line] = _info(logs, "Scope git settings")
    assert "fetch timeout none, clone timeout none," in line


def test_the_preload_logs_its_time_and_the_close_of_its_redis_client(
    preload: Callable[[], None],
) -> None:
    """The preload logs the close of its Redis client, then its time.

    In this order: the close, before the fork; then the time from the
    preload's start to the fork, the sync's share included.
    """
    with capture_records() as logs:
        preload()

    lines = [
        r["message"]
        for r in logs.emitted
        if r["level"].name == "INFO" and r["message"].startswith(("Preload:", "Preload took"))
    ]
    assert len(lines) == 2, lines
    assert lines[0] == "Preload: closed its Redis client, before the workers are forked"
    assert lines[1].startswith("Preload took ")
    assert lines[1].endswith("s of it in the scopes' sync")


def test_a_failed_redis_close_is_not_logged_as_closed(
    preload: Callable[[], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    class _CloseFails:
        def __init__(self, url: str) -> None:
            pass

        async def close(self) -> Never:
            msg = "Timed out closing connection"
            raise ConnectionError(msg)

    monkeypatch.setattr(task_module, "RedisDB", _CloseFails)

    with capture_records() as logs:
        preload()

    assert _info(logs, "Preload: closed") == []
    assert len(_info(logs, "Preload took ")) == 1


# --- the stop of a git that ran past its time ------------------------------------

# Longer than any step here takes; the kill grace of a git that exits on SIGTERM.
STUCK_AFTER = 30.0


@_needs_git
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("grace", "how"),
    [(STUCK_AFTER, "): SIGTERM was enough"), (0.0, ") with SIGKILL")],
    ids=["sigterm", "sigkill"],
)
async def test_a_stopped_git_command_line_op_logs_how_it_was_stopped(
    blackhole: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
    *,
    grace: float,
    how: str,
) -> None:
    """A git command-line op stopped at its timeout logs how it was stopped.

    A clone of a remote that never answers, stopped at its timeout: git
    exits on SIGTERM; with no kill grace it gets SIGKILL at once. The line
    names the op and its clone, never the URL (a token in it here).

    Mutation: dropping the line on either stop path.
    """
    an_hour = 3600.0
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", an_hour)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", an_hour)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", grace)
    url = f"http://oauth2:{_TOKEN}@127.0.0.1:{blackhole}/repo.git"
    scope = _scope("s-0", url, "master")
    clone = GitPolicyFetcher.repo_clone_path(tmp_path / "base", scope.policy)
    svc = _service(tmp_path / "base", [scope])

    def _git_waits_for_the_remote() -> bool:
        running = processes_with(f":{blackhole}/repo.git")
        return any("remote-http" in command for _, _, command in running)

    clock = LoopClock()
    with capture_records() as logs:
        sync = asyncio.ensure_future(svc.sync_scope(scope_id="s-0"))
        async with asyncio.timeout(STUCK_AFTER):
            # The process table sets no event to wait on.
            while not _git_waits_for_the_remote():  # noqa: ASYNC110
                await asyncio.sleep(0.02)
        await loop_turns()
        clock.advance(an_hour)
        async with asyncio.timeout(STUCK_AFTER):
            await sync

    [line] = _info(logs, "Stopped git")
    assert line.startswith(f"Stopped git clone into {clone} (pid ")
    assert line.endswith(how)
    assert not [r for r in logs.emitted if _TOKEN in r["message"]]


def _group(tmp_path: Path, *, ignore_term: bool) -> subprocess.Popen[bytes]:
    ready = tmp_path / "ready"
    trap = 'trap "" TERM; ' if ignore_term else ""
    proc = subprocess.Popen(  # noqa: S603  # the test's own fixed sh command, no outside input
        ["/bin/sh", "-c", f'{trap}: > "$1"; /bin/sleep 300', "sh", str(ready)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    deadline = time.monotonic() + STUCK_AFTER
    while not ready.exists():
        assert time.monotonic() < deadline, "the command never ran"
        time.sleep(0.01)
    return proc


@pytest.mark.skipif(sys.platform == "win32", reason="process groups")
@pytest.mark.parametrize(
    ("ignore_term", "grace", "how"),
    [(False, STUCK_AFTER, ": SIGTERM was enough"), (True, 0.3, " with SIGKILL")],
    ids=["sigterm", "sigkill"],
)
def test_a_stopped_repack_git_logs_how_it_was_stopped(
    tmp_path: Path, *, ignore_term: bool, grace: float, how: str
) -> None:
    proc = _group(tmp_path, ignore_term=ignore_term)
    try:
        with capture_records() as logs:
            assert git_fetcher._stop_repack(proc, grace, "git repack in /clones/x")
    finally:
        if proc.returncode is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()

    assert _info(logs, "Stopped") == [f"Stopped git repack in /clones/x (pid {proc.pid}){how}"]
