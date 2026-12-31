"""A policy source that keeps failing logs one ERROR an hour; a metric counts each try.

A scope's clone or fetch that fails at the remote (a git error or a timeout)
logs at ERROR the first time since the source last worked, then once an hour
while it goes on; the hour counts for each reason it fails for. Every other
failure, and what each of its tries logs, is at DEBUG, but for a WARNING that
says something new, which has an hour of its own. The next success logs one
INFO line. The failure line names the repository as its metrics do (``repo``).
opal_server.scopes.git_op_failures counts every failure, a git error tagged
with its ``cause``. A repository that readiness waits for
(SCOPES_READY_REQUIRED_REPOS) logs every failure at ERROR. A branch the remote
lacks is counted in opal_server.scopes.missing_branches, and logged the same
way: an ERROR once, DEBUG while it stays missing, and INFO when a sync finds it
again.
"""

import datetime as dt
import hashlib
import shutil
from collections.abc import Awaitable, Callable
from pathlib import Path
from signal import SIGKILL, Signals
from typing import Any, cast

import pygit2
import pytest
from fastapi_websocket_pubsub import PubSubEndpoint
from opal_common.monitoring import metrics
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import capture_records, starting_with
from opal_server import git_cli, git_fetcher, source_trouble
from opal_server.config import opal_server_config
from opal_server.git_cli import (
    CloneTooLargeError,
    GitCliError,
    GitCliHostKeyError,
    GitCliLocalError,
    GitCliRefusedSourceError,
    GitCliTimeoutError,
    OnGone,
)
from opal_server.git_fetcher import GitPolicyFetcher, _git_error_cause
from opal_server.health import emit_repo_fetch_metrics
from opal_server.scopes.scope_repository import ScopeRepository
from opal_server.scopes.service import ScopesService
from opal_server.scopes.source_url import ScopeSourceRefusedError
from opal_server.source_trouble import TroubleKind
from opal_server.tests.conftest import GitOrigin
from opal_server.tests.git_clone import (
    ManualClock,
    RecordedUpdates,
    TimeWith,
    fresh_fetcher_state,
    git_op_failures,
    updates_of,
)
from opal_server.tests.scope_fakes import ReadOnlyScopeStore, RecordingPubSub, ScopeStore

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

_Emitted = list[tuple[str, dict[str, str] | None]]
_CLONE_LINE = "Could not clone repo at "
_FETCH_LINE = "Could not fetch policy for scope "
_TIMEOUT_LINE = "Timed out fetching "
_MISSING_LINE = "Did not find target branch on remote: "
_MISSING_METRIC = "opal_server.scopes.missing_branches"
# How a failed op ends, as its on_gone is told (git_cli.OnGone).
_OP_FAILED = False
_KEY_REJECTED = "git@git.example.com: Permission denied (publickey)."


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    fresh_fetcher_state(monkeypatch)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 60.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [])


def _source(url: str, branch: str = "master") -> GitPolicyScopeSource:
    return GitPolicyScopeSource(source_type="git", url=url, branch=branch, auth=NoAuthData())


def _fetcher(base: Path, source: GitPolicyScopeSource) -> GitPolicyFetcher:
    return GitPolicyFetcher(base, "scope-1", source, callbacks=RecordedUpdates())


def _levels(records: list[dict[str, Any]], prefix: str) -> list[str]:
    return [r["level"].name for r in starting_with(records, prefix)]


def _recovered(records: list[dict[str, Any]]) -> list[tuple[str, str]]:
    return [
        (r["level"].name, r["message"])
        for r in records
        if r["message"].startswith("Source ") and " recovered after " in r["message"]
    ]


def _failing_with(*errors: Exception) -> Callable[..., Awaitable[None]]:
    """A cli_clone or cli_fetch that fails with each of ``errors`` in turn."""
    left = iter(errors)

    async def failed(*_args: object, on_gone: OnGone, **_kwargs: object) -> None:
        on_gone(_OP_FAILED)
        raise next(left)

    return failed


# --- the cause tag ------------------------------------------------------------


@pytest.mark.parametrize(
    ("printed", "cause"),
    [
        (
            (
                "git@github.com: Permission denied (publickey).\n"
                "fatal: Could not read from remote repository."
            ),
            "key_rejected",
        ),
        (
            (
                "remote: Invalid username or password.\n"
                "fatal: Authentication failed for 'https://github.com/org/repo.git/'"
            ),
            "key_rejected",
        ),
        (
            "fatal: could not read Username for 'https://github.com': terminal prompts disabled",
            "key_rejected",
        ),
        (
            (
                "fatal: unable to access 'https://git.example.com/org/repo.git/': "
                "The requested URL returned error: 403"
            ),
            "key_rejected",
        ),
        (
            "ERROR: Repository not found.\nfatal: Could not read from remote repository.",
            "repo_not_found",
        ),
        (
            (
                "remote: Repository not found.\n"
                "fatal: repository 'https://github.com/org/gone.git/' not found"
            ),
            "repo_not_found",
        ),
        (
            (
                "remote: The project you were looking for could not be found or you don't "
                "have permission to view it."
            ),
            "repo_not_found",
        ),
        ("fatal: '/srv/gone.git' does not appear to be a git repository", "repo_not_found"),
        (
            (
                "fatal: unable to access 'https://git.example.com/org/gone.git/': "
                "The requested URL returned error: 404"
            ),
            "repo_not_found",
        ),
        ("We have moved our SSH host to ssh.bitbucket.org", "host_moved"),
        ("fatal: the remote end hung up unexpectedly", "other"),
        # git's own closing lines alone say nothing of the cause.
        (
            (
                "fatal: Could not read from remote repository.\n\nPlease make sure you have "
                "the correct access rights\nand the repository exists."
            ),
            "other",
        ),
        ("fatal: remote error: refused for the test", "other"),
        ("", "other"),
    ],
)
def test_a_git_error_is_tagged_with_its_cause(printed: str, cause: str) -> None:
    assert _git_error_cause(GitCliError(128, printed)) == cause


def test_a_libgit2_error_is_tagged_from_its_message() -> None:
    assert _git_error_cause(pygit2.GitError("remote: Repository not found.")) == "repo_not_found"


# --- a clone that keeps failing ---------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("backoff_base", [0.0, 10.0], ids=["backoff-off", "backoff-on"])
async def test_a_clone_that_keeps_failing_logs_one_error_then_its_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_origin: Callable[[Path], GitOrigin],
    emitted: _Emitted,
    backoff_base: float,
) -> None:
    """With the backoff on or off: one ERROR, DEBUG after it, one INFO at the recovery.

    The first failure's line keeps its text and its ERROR level at OPAL's
    default log level: alerts key on that text at error status.

    Mutation: logging every failure at ERROR gives two ERROR lines; keying the
    first failure on the backoff logs two ERROR lines with it off; not dropping
    the record at the success logs the clone's next failure at DEBUG.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_BACKOFF_BASE_SECONDS", backoff_base)
    origin_path = tmp_path / "origin.git"
    url = f"file://{origin_path}"
    fetcher = _fetcher(tmp_path / "base", _source(url))

    with capture_records() as failing:
        await fetcher.fetch_and_notify_on_changes()
        await fetcher.fetch_and_notify_on_changes()

    assert _levels(failing.emitted, _CLONE_LINE) == ["ERROR", "DEBUG"]
    assert len(starting_with(failing.deployed, _CLONE_LINE)) == 1
    assert (
        git_op_failures(emitted)
        == [{"op": "clone", "reason": "git_error", "cause": "repo_not_found"}] * 2
    )

    make_origin(origin_path)
    with capture_records() as recovering:
        await fetcher.fetch_and_notify_on_changes()

    assert _recovered(recovering.emitted) == [("INFO", f"Source {url} recovered after 2 failures")]

    shutil.rmtree(origin_path)
    with pytest.raises(GitCliError) as first:
        await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    with pytest.raises(GitCliError) as second:
        await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert not fetcher.repeats_logged_failure(first.value)
    assert fetcher.repeats_logged_failure(second.value)


@pytest.mark.asyncio
async def test_a_clone_that_fails_for_another_reason_logs_another_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A git host that timed out, then answers and rejects the key: an ERROR for each.

    Mutation: keeping that the source failed, and not why, logs the first
    timeout's ERROR alone.
    """
    timed_out = GitCliTimeoutError("git clone exceeded 60s")
    rejected = GitCliError(128, _KEY_REJECTED)
    monkeypatch.setattr(git_fetcher, "cli_clone", _failing_with(timed_out, rejected, rejected))
    fetcher = _fetcher(tmp_path / "base", _source(f"file://{tmp_path / 'origin.git'}"))

    with capture_records() as logs:
        for _ in range(3):
            await fetcher.fetch_and_notify_on_changes()

    assert _levels(logs.emitted, _CLONE_LINE) == ["ERROR", "ERROR", "DEBUG"]
    shown = [r["message"] for r in starting_with(logs.deployed, _CLONE_LINE)]
    assert [_KEY_REJECTED in message for message in shown] == [False, True]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "between",
    [
        CloneTooLargeError("the clone takes 2 bytes"),
        GitCliHostKeyError(128, "Host key verification failed."),
        GitCliRefusedSourceError(128, "fatal: the host resolves to no address"),
        ScopeSourceRefusedError("the settings refuse the source"),
        GitCliLocalError(128, "fatal: the resolver did not answer"),
    ],
    ids=lambda error: type(error).__name__,
)
async def test_a_failure_logged_every_time_leaves_the_others_their_hour(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, between: Exception
) -> None:
    """A timeout before one and a timeout after it are two of the same.

    Mutation: dropping the first timeout's record with the failure between
    them logs the second timeout at ERROR.
    """
    timed_out = GitCliTimeoutError("git clone exceeded 60s")
    monkeypatch.setattr(git_fetcher, "cli_clone", _failing_with(timed_out, between, timed_out))
    fetcher = _fetcher(tmp_path / "base", _source(f"file://{tmp_path / 'origin.git'}"))

    with capture_records() as logs:
        for _ in range(3):
            await fetcher.fetch_and_notify_on_changes()

    assert _levels(logs.emitted, _CLONE_LINE) == ["ERROR", "DEBUG"]


@pytest.mark.asyncio
async def test_a_clone_not_made_is_an_error_and_leaves_a_timeout_its_hour(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clone that a failed delete holds back has a reason of its own.

    Mutation: one record for all of the source's reasons logs the second
    timeout at ERROR.
    """
    timed_out = GitCliTimeoutError("git clone exceeded 60s")
    monkeypatch.setattr(git_fetcher, "cli_clone", _failing_with(timed_out, timed_out))
    fetcher = _fetcher(tmp_path / "base", _source(f"file://{tmp_path / 'origin.git'}"))

    def cannot_delete(_path: str) -> bool:
        raise PermissionError

    with capture_records() as logs:
        await fetcher.fetch_and_notify_on_changes()
        (fetcher._repo_path / "left").mkdir(parents=True)
        with monkeypatch.context() as patched:
            patched.setattr(git_fetcher, "_rmtree_unless_locked", cannot_delete)
            await fetcher.fetch_and_notify_on_changes()
        await fetcher.fetch_and_notify_on_changes()

    assert _levels(logs.emitted, "Not cloning ") == ["ERROR"]
    assert _levels(logs.emitted, _CLONE_LINE) == ["ERROR", "DEBUG"]


@pytest.mark.asyncio
async def test_a_required_repository_logs_every_failure_at_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Readiness waits for it, so each failure is worth an ERROR.

    Mutation: leaving out the required-repository check gives ERROR, DEBUG.
    """
    url = f"file://{tmp_path / 'origin.git'}"
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [url])
    fetcher = _fetcher(tmp_path / "base", _source(url))

    with capture_records() as logs:
        await fetcher.fetch_and_notify_on_changes()
        await fetcher.fetch_and_notify_on_changes()

    assert _levels(logs.emitted, _CLONE_LINE) == ["ERROR", "ERROR"]


@pytest.mark.asyncio
async def test_a_source_that_goes_away_logs_its_next_failure_at_error(tmp_path: Path) -> None:
    """A purge drops what was logged of the source: a scope that brings it back logs an ERROR.

    Both for the source's next failure and for the next absence of its branch.

    Mutation: keeping failures_logged past forget_source_backoff gives DEBUG
    for the clone; keeping missing_branches gives DEBUG for the branch.
    """
    url = f"file://{tmp_path / 'origin.git'}"
    failing = _fetcher(tmp_path / "base", _source(url))
    missing = GitPolicyFetcher(tmp_path / "base", "s-gone", _source(url, "gone"))
    await failing.fetch_and_notify_on_changes()
    missing._report_missing_branch()

    GitPolicyFetcher.forget_source_backoff(failing.clone_source_id)
    with capture_records() as logs:
        await failing.fetch_and_notify_on_changes()
        missing._report_missing_branch()

    assert _levels(logs.emitted, _CLONE_LINE) == ["ERROR"]
    assert _levels(logs.emitted, _MISSING_LINE) == ["ERROR"]


@pytest.mark.asyncio
async def test_a_worker_forked_after_the_preload_logs_its_own_first_error(tmp_path: Path) -> None:
    """What the preload logged at ERROR is not taken for a repeat in the workers forked after it.

    The gunicorn master runs reset_caches before it forks the workers, and
    never syncs again: a worker that becomes the leader after another leader
    saw the source work again must log the source's next failure, and the
    next absence of its branch, at ERROR.

    Mutation: leaving failures_logged out of reset_caches gives DEBUG for the
    clone; leaving missing_branches out gives DEBUG for the branch, and
    leaving source_trouble.logged out gives it for the damaged clone.
    """
    failing = _fetcher(tmp_path / "base", _source(f"file://{tmp_path / 'origin.git'}"))
    missing = GitPolicyFetcher(tmp_path, "s", _source("https://git.example.com/a.git", "gone"))
    await failing.fetch_and_notify_on_changes()
    missing._report_missing_branch()
    assert failing._level_of_damage() == "WARNING"

    GitPolicyFetcher.reset_caches()
    with capture_records() as logs:
        await failing.fetch_and_notify_on_changes()
        missing._report_missing_branch()

    assert _levels(logs.emitted, _CLONE_LINE) == ["ERROR"]
    assert _levels(logs.emitted, _MISSING_LINE) == ["ERROR"]
    assert failing._level_of_damage() == "WARNING"


# --- a fetch that keeps failing -----------------------------------------------------


@pytest.mark.asyncio
async def test_a_fetch_that_keeps_timing_out_logs_one_error_then_its_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_origin: GitOrigin, emitted: _Emitted
) -> None:
    """A fetch past its timeout logs as a git error does: ERROR, DEBUG, then INFO at the recovery.

    Each timeout is counted.

    Mutation: logging the timeout at ERROR every time gives two ERROR lines.
    """
    fetcher = _fetcher(tmp_path / "base", _source(git_origin.url))
    await fetcher.fetch_and_notify_on_changes()  # clones
    real_cli_fetch = git_fetcher.cli_fetch

    async def timed_out(*_args: object, on_gone: OnGone, **_kwargs: object) -> None:
        on_gone(_OP_FAILED)
        msg = "git fetch exceeded 60s"
        raise GitCliTimeoutError(msg)

    monkeypatch.setattr(git_fetcher, "cli_fetch", timed_out)
    with capture_records() as failing:
        await fetcher.fetch_and_notify_on_changes(force_fetch=True)
        await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    monkeypatch.setattr(git_fetcher, "cli_fetch", real_cli_fetch)
    git_origin.commit("master")
    with capture_records() as recovering:
        await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert _levels(failing.emitted, _TIMEOUT_LINE) == ["ERROR", "DEBUG"]
    assert len(starting_with(failing.deployed, _TIMEOUT_LINE)) == 1
    assert git_op_failures(emitted) == [{"op": "fetch", "reason": "timeout"}] * 2
    assert _recovered(recovering.emitted) == [
        ("INFO", f"Source {git_origin.url} recovered after 2 failures")
    ]


@pytest.mark.asyncio
async def test_sync_scope_logs_a_failing_fetch_at_error_once_per_source(
    tmp_path: Path, git_origin: GitOrigin, emitted: _Emitted
) -> None:
    """One ERROR for the source, whichever scope fails first; INFO once it fetches again.

    Two scopes share the clone. After the source's first ERROR, its next
    failures log at DEBUG for both scopes; its recovery logs one INFO, and the
    failure after it an ERROR again. Every failure is counted.

    Mutation: deciding the level per scope logs s2's first failure at ERROR;
    ignoring repeats_logged_failure in sync_scope logs four ERROR lines.
    """
    scopes = [Scope(scope_id=s, policy=_source(git_origin.url)) for s in ("s1", "s2")]
    service = ScopesService(
        base_dir=tmp_path / "opal",
        scopes=cast(ScopeRepository, ReadOnlyScopeStore(scopes)),
        pubsub_endpoint=cast(PubSubEndpoint, RecordingPubSub()),
    )
    await service.sync_scope(scope_id="s1")  # clones
    moved = tmp_path / "moved.git"

    shutil.move(git_origin.path, moved)
    with capture_records() as failing:
        await service.sync_scope(scope_id="s1", force_fetch=True)
        await service.sync_scope(scope_id="s1", force_fetch=True)
        await service.sync_scope(scope_id="s2", force_fetch=True)
    shutil.move(moved, git_origin.path)
    with capture_records() as recovering:
        await service.sync_scope(scope_id="s1", force_fetch=True)
    shutil.move(git_origin.path, moved)
    with capture_records() as failing_again:
        await service.sync_scope(scope_id="s2", force_fetch=True)

    assert [
        (r["level"].name, r["message"].split(" (", 1)[0])
        for r in starting_with(failing.emitted, _FETCH_LINE)
    ] == [
        ("ERROR", f"{_FETCH_LINE}s1"),
        ("DEBUG", f"{_FETCH_LINE}s1"),
        ("DEBUG", f"{_FETCH_LINE}s2"),
    ]
    assert _recovered(recovering.emitted) == [
        ("INFO", f"Source {git_origin.url} recovered after 3 failures")
    ]
    assert _levels(failing_again.emitted, _FETCH_LINE) == ["ERROR"]
    assert (
        git_op_failures(emitted)
        == [{"op": "fetch", "reason": "git_error", "cause": "repo_not_found"}] * 4
    )


@pytest.mark.asyncio
async def test_a_fetch_that_fails_for_another_reason_logs_another_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_origin: GitOrigin
) -> None:
    """As for a clone: a timeout, then a rejected key, is an ERROR each; the key again is DEBUG.

    Mutation: keeping that the source failed, and not why, logs both failures
    of the rejected key at DEBUG.
    """
    scope = Scope(scope_id="s1", policy=_source(git_origin.url))
    service = ScopesService(
        base_dir=tmp_path / "opal",
        scopes=cast(ScopeRepository, ReadOnlyScopeStore([scope])),
        pubsub_endpoint=cast(PubSubEndpoint, RecordingPubSub()),
    )
    await service.sync_scope(scope_id="s1")  # clones
    rejected = GitCliError(128, _KEY_REJECTED)
    failed = _failing_with(GitCliTimeoutError("git fetch exceeded 60s"), rejected, rejected)
    monkeypatch.setattr(git_fetcher, "cli_fetch", failed)

    with capture_records() as logs:
        for _ in range(3):
            await service.sync_scope(scope_id="s1", force_fetch=True)

    assert _levels(logs.emitted, _TIMEOUT_LINE) == ["ERROR"]
    assert _levels(logs.emitted, _FETCH_LINE) == ["ERROR", "DEBUG"]


# --- a source that keeps failing for hours ------------------------------------------


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """What is read as the time of a source's backoff, and of what was logged of it."""
    manual = ManualClock()
    for module in (git_fetcher, source_trouble):
        monkeypatch.setattr(module, "time", TimeWith(manual))
    return manual


def _service(tmp_path: Path, *sources: GitPolicyScopeSource) -> ScopesService:
    """A service with a scope on each source: s1, s2 and so on."""
    scopes = [Scope(scope_id=f"s{n}", policy=policy) for n, policy in enumerate(sources, start=1)]
    return ScopesService(
        base_dir=tmp_path / "opal",
        scopes=cast(ScopeRepository, ReadOnlyScopeStore(scopes)),
        pubsub_endpoint=cast(PubSubEndpoint, RecordingPubSub()),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("op", "error", "prefix"),
    [
        ("cli_clone", GitCliError(128, _KEY_REJECTED), _CLONE_LINE),
        ("cli_clone", GitCliTimeoutError("git clone exceeded 60s"), _CLONE_LINE),
        ("cli_fetch", GitCliError(128, _KEY_REJECTED), _FETCH_LINE),
        ("cli_fetch", GitCliTimeoutError("git fetch exceeded 60s"), _TIMEOUT_LINE),
    ],
    ids=["clone-error", "clone-timeout", "fetch-error", "fetch-timeout"],
)
async def test_a_failure_that_goes_on_is_an_error_again_once_an_hour(
    *,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git_origin: GitOrigin,
    clock: ManualClock,
    op: str,
    error: Exception,
    prefix: str,
) -> None:
    """The source stays in the logs of its outage, with how long it has been failing by then.

    Mutation: leaving out how long ago the last ERROR was logs one ERROR in
    all; counting the hour from the last failure, and not from the last ERROR,
    does too; leaving out the note leaves the line without the count.
    """
    service = _service(tmp_path, _source(git_origin.url))
    if op == "cli_fetch":
        await service.sync_scope(scope_id="s1")  # clones
    minutes = (0, 30, 59, 60, 119, 120)
    monkeypatch.setattr(git_fetcher, op, _failing_with(*[error] * len(minutes)))
    start = clock.now

    with capture_records() as logs:
        for minute in minutes:
            clock.now = start + 60 * minute
            await service.sync_scope(scope_id="s1", force_fetch=True)

    failed = starting_with(logs.emitted, prefix)
    assert [r["level"].name for r in failed] == [
        "ERROR",
        "DEBUG",
        "DEBUG",
        "ERROR",
        "DEBUG",
        "ERROR",
    ]
    repo = GitPolicyFetcher.repo_hash(git_origin.url)[:12]
    assert [r["message"].rpartition(" (")[2] for r in failed] == [
        f"repo:{repo}; failures in a row: {n})" for n in range(1, 7)
    ]


@pytest.mark.asyncio
async def test_a_local_failure_of_the_leaders_own_tries_is_an_error_once_an_hour(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    """The leader tries a failed refresh again each minute: a full disk is no ERROR each time.

    Mutation: leaving out how long ago the last ERROR was logs one ERROR.
    """
    no_disk = GitCliLocalError(128, "fatal: no space left on device")
    monkeypatch.setattr(git_fetcher, "cli_clone", _failing_with(no_disk, no_disk, no_disk))
    source = _source(f"file://{tmp_path / 'origin.git'}")
    fetcher = GitPolicyFetcher(tmp_path / "base", "scope-1", source, counts_in_backoff=False)
    start = clock.now

    with capture_records() as logs:
        for minute in (0, 59, 60):
            clock.now = start + 60 * minute
            await fetcher.fetch_and_notify_on_changes()

    assert _levels(logs.emitted, "Could not clone ") == ["ERROR", "DEBUG", "ERROR"]


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["cli_clone", "cli_fetch"])
async def test_a_source_that_fails_for_two_reasons_in_turn_logs_each_once_an_hour(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git_origin: GitOrigin,
    clock: ManualClock,
    op: str,
) -> None:
    """A host that times out and refuses in turn: two ERROR lines an hour, not one for each try.

    Mutation: keeping the last reason alone logs each try at ERROR.
    """
    service = _service(tmp_path, _source(git_origin.url))
    if op == "cli_fetch":
        await service.sync_scope(scope_id="s1")  # clones
    timed_out, rejected = GitCliTimeoutError("git ran past 60s"), GitCliError(128, _KEY_REJECTED)
    minutes = (0, 1, 2, 59, 60, 61, 62)
    errors = [rejected if n % 2 else timed_out for n in range(len(minutes))]
    monkeypatch.setattr(git_fetcher, op, _failing_with(*errors))
    start = clock.now

    with capture_records() as logs:
        for minute in minutes:
            clock.now = start + 60 * minute
            await service.sync_scope(scope_id="s1", force_fetch=True)

    failed = [
        r["level"].name
        for r in logs.emitted
        if r["message"].startswith((_CLONE_LINE, _TIMEOUT_LINE, _FETCH_LINE))
    ]
    assert failed == ["ERROR", "ERROR", "DEBUG", "DEBUG", "ERROR", "ERROR", "DEBUG"]


_HEAD = "refs/remotes/origin/master"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("head", "line"),
    [("1" * 40, "Repo at "), ("no commit", "Invalid repo at ")],
    ids=["a clone without its head", "a corrupt clone"],
)
async def test_a_clone_damaged_while_its_source_fails_is_a_warning_once_an_hour(
    tmp_path: Path, git_origin: GitOrigin, clock: ManualClock, head: str, line: str
) -> None:
    """Its scopes have no policy until it is replaced, and the failure line says nothing of it.

    Mutation: DEBUG, as for the lines that every try logs; a WARNING at each try.
    """
    service = _service(tmp_path, _source(git_origin.url))
    await service.sync_scope(scope_id="s1")  # clones
    git_origin.path.rename(tmp_path / "away")
    await service.sync_scope(scope_id="s1", force_fetch=True)
    [clone] = (tmp_path / "opal" / "git_sources").glob("*-0")
    (clone / ".git" / _HEAD).write_text(head + "\n")
    start = clock.now

    with capture_records() as logs:
        for minute in (1, 2, 60, 61):
            clock.now = start + 60 * minute
            await service.sync_scope(scope_id="s1")

    assert _levels(logs.emitted, line) == ["WARNING", "DEBUG", "DEBUG", "WARNING"]


class _IgnoresSigterm:
    """The process group of a git that only SIGKILL ends."""

    pid = 4711

    def __init__(self) -> None:
        self.killed = False

    def signal(self, sent: Signals) -> None:
        self.killed = self.killed or sent is SIGKILL

    async def wait(self, _timeout: float) -> bool:
        return self.killed


@pytest.mark.asyncio
async def test_a_git_that_needs_a_sigkill_is_a_warning_once_an_hour_while_its_source_fails(
    tmp_path: Path, clock: ManualClock
) -> None:
    """No other line says that git outlives its SIGTERM. Each time for a source that works.

    A git that lists branches writes nothing, and its line stays at DEBUG.

    Mutation: DEBUG while the source fails; a WARNING at each of its tries.
    """
    op = git_cli._Op("fetch of a clone", tmp_path / "source", None, clean_up=lambda _status: True)

    async def is_stopped(minute: float) -> str:
        clock.now = 60 * minute
        with capture_records() as logs:
            assert await git_cli._stop(cast(Any, _IgnoresSigterm()), op, 5.0)
        [level] = _levels(logs.emitted, "git fetch of a clone (pid 4711) still running 5.0s after ")
        return level

    assert [await is_stopped(minute) for minute in (0, 1)] == ["WARNING", "WARNING"]
    source_trouble.note_failure("source", TroubleKind.UNREACHABLE)
    assert [await is_stopped(minute) for minute in (2, 60, 61, 62)] == [
        "DEBUG",
        "DEBUG",
        "WARNING",
        "DEBUG",
    ]
    source_trouble.clear("source")
    source_trouble.note_failure("source", TroubleKind.UNREACHABLE)
    assert await is_stopped(63) == "WARNING"
    op.quiet_stop = True
    assert await is_stopped(200) == "DEBUG"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("asked", "broken", "line"),
    [
        ({"scope_id": "s1"}, None, "Repo not found at "),
        ({"scope_id": "s1", "hinted_hash": "f" * 40}, {}, "Hinted commit hash was not found "),
        ({"scope_id": "s2"}, {}, "Target branch was not found "),
        ({"scope_id": "s1", "fresh_within": 55.0, "force_fetch": True}, {}, "Cold-start fetching "),
        ({"scope_id": "s1"}, {_HEAD: "1" * 40}, "Repo at "),
        ({"scope_id": "s1"}, {_HEAD: "no commit"}, "Invalid repo at "),
    ],
    ids=[
        "no clone",
        "a commit it lacks",
        "a branch it lacks",
        "a waiting client",
        "a clone without its head",
        "a corrupt clone",
    ],
)
async def test_the_tries_of_a_source_that_keeps_failing_log_nothing_above_debug(
    *,
    tmp_path: Path,
    git_origin: GitOrigin,
    clock: ManualClock,
    asked: dict[str, Any],
    broken: dict[str, str] | None,
    line: str,
) -> None:
    """For the hour after its ERROR, whatever each sync fetches or clones the source for.

    ``asked`` is what the syncs are asked for, ``broken`` what the clone's git directory
    holds instead (None: there is no clone), and ``line`` what a try logs besides its failure.

    Mutation: leaving any of the lines of a try at INFO or WARNING, such as
    "Cloning repo at", logs it for each of them.
    """
    service = _service(tmp_path, _source(git_origin.url), _source(git_origin.url, "later"))
    if broken is not None:
        await service.sync_scope(scope_id="s1")  # clones
        [clone] = (tmp_path / "opal" / "git_sources").glob("*-0")
        for name, content in broken.items():
            (clone / ".git" / name).parent.mkdir(parents=True, exist_ok=True)
            (clone / ".git" / name).write_text(content + "\n")
    git_origin.path.rename(tmp_path / "away")

    with capture_records() as first:
        await service.sync_scope(**asked)
    start = clock.now
    with capture_records() as logs:
        for minute in (1, 30, 59):
            clock.now = start + 60 * minute
            await service.sync_scope(**asked)

    assert len(starting_with(first.deployed, line)) == 1
    assert "ERROR" in [r["level"].name for r in first.deployed]
    source_id = GitPolicyFetcher.source_id(_source(git_origin.url))
    assert GitPolicyFetcher.fetch_failures == {source_id: 4}
    assert [r["message"] for r in logs.deployed] == []


@pytest.mark.asyncio
async def test_a_clone_is_announced_at_info_unless_the_last_try_failed(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    """INFO, DEBUG until a clone works, then INFO again.

    Mutation: deciding it by the failure's level, which is an ERROR again
    after an hour, or never going back to INFO after the success.
    """
    service = _service(tmp_path, _source(git_origin.url))
    away = git_origin.path.rename(tmp_path / "away")

    with capture_records() as logs:
        await service.sync_scope(scope_id="s1")
        await service.sync_scope(scope_id="s1")
        away.rename(git_origin.path)
        await service.sync_scope(scope_id="s1")
        [clone] = (tmp_path / "opal" / "git_sources").glob("*-0")
        shutil.rmtree(clone)
        await service.sync_scope(scope_id="s1")

    assert _levels(logs.emitted, "Cloning repo at ") == ["INFO", "DEBUG", "DEBUG", "INFO"]


# --- the repository a failure line names ---------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        GitCliTimeoutError("git clone exceeded 60s"),
        GitCliError(128, _KEY_REJECTED),
        CloneTooLargeError("the clone takes 2 bytes"),
        GitCliHostKeyError(128, "Host key verification failed."),
        GitCliRefusedSourceError(128, "fatal: the host resolves to no address"),
        ScopeSourceRefusedError("the settings refuse the source"),
    ],
    ids=lambda error: type(error).__name__,
)
async def test_a_failure_line_names_the_repository_as_its_metric_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """Who sees repo_fetch_failures rise finds the URL by the ``repo`` tag, whatever the reason.

    Mutation: leaving the note out of one of the lines; a ``repo`` that is not
    the start of the source id.
    """
    sent: list[tuple[str, float, dict[str, str]]] = []

    def gauge(metric: str, value: float, tags: dict[str, str] | None = None) -> None:
        sent.append((metric, value, tags or {}))

    monkeypatch.setattr(metrics, "gauge", gauge)
    monkeypatch.setattr(git_fetcher, "cli_clone", _failing_with(error, error))
    url = f"file://{tmp_path / 'origin.git'}"
    fetcher = _fetcher(tmp_path / "base", _source(url))

    with capture_records() as logs:
        await fetcher.fetch_and_notify_on_changes()
        await fetcher.fetch_and_notify_on_changes()
    emit_repo_fetch_metrics(tmp_path / "base")

    [(failures, tags)] = [
        (value, tags) for metric, value, tags in sent if metric.endswith(".repo_fetch_failures")
    ]
    assert failures == 2
    named = [r["message"] for r in logs.emitted if "failures in a row" in r["message"]]
    assert [url in message for message in named] == [True, True]
    assert [message.rpartition(" (")[2] for message in named] == [
        f"repo:{tags['repo']}; failures in a row: {n})" for n in (1, 2)
    ]


@pytest.mark.parametrize(
    "url",
    [
        "https://git.example.com/org/policy.git",
        "ssh://git@git.example.com/org/policy.git",
        "git@git.example.com:org/policy.git",
    ],
)
def test_a_url_without_a_credential_is_named_by_its_sha256(tmp_path: Path, url: str) -> None:
    """As the monitoring docs say it is: a user of SSH is no credential."""
    tag = hashlib.sha256(url.encode()).hexdigest()[:12]
    assert _fetcher(tmp_path, _source(url)).failures_note() == f"(repo:{tag})"


@pytest.mark.parametrize(
    "url",
    [
        "https://user:password@git.example.com/org/policy.git",
        "https://token@git.example.com/org/policy.git",
        "https://token:@git.example.com/org/policy.git",
        "ssh://git:password@git.example.com/org/policy.git",
        "https://git.example.com/org/policy.git?access_token=token",
    ],
    ids=[
        "password",
        "token as the user",
        "token and no password",
        "ssh password",
        "token in the query",
    ],
)
def test_a_url_that_holds_a_credential_is_not_named_by_its_hash(tmp_path: Path, url: str) -> None:
    """The tag is made from the URL. Mutation: naming the ``repo`` of every source."""
    fetcher = _fetcher(tmp_path, _source(url))

    note = fetcher.failures_note()

    assert note == "(repo: not shown, as the URL holds a credential)"
    assert fetcher.clone_source_id[:12] not in note


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "asked_for",
    [
        pytest.param([True, False, False], id="after a refresh that failed"),
        pytest.param([False, False], id="alone"),
    ],
)
async def test_the_recovery_counts_the_tries_the_leader_made_by_itself(
    tmp_path: Path, make_origin: Callable[[Path], GitOrigin], asked_for: list[bool]
) -> None:
    """The line gives the number of the last failure's line, also when nobody asked for a try.

    Mutation: with the failures that count in the backoff alone, the first says 1 failure, and
    the second logs no recovery at all.
    """
    origin_path = tmp_path / "origin.git"
    url = f"file://{origin_path}"

    def fetcher(*, asked_for: bool) -> GitPolicyFetcher:
        return GitPolicyFetcher(
            tmp_path / "base", "scope-1", _source(url), counts_in_backoff=asked_for
        )

    with capture_records() as failing:
        for asked in asked_for:
            await fetcher(asked_for=asked).fetch_and_notify_on_changes()
    make_origin(origin_path)
    with capture_records() as recovering:
        await fetcher(asked_for=False).fetch_and_notify_on_changes()

    last_failure = starting_with(failing.emitted, _CLONE_LINE)[-1]["message"]
    assert last_failure.endswith(f"; failures in a row: {len(asked_for)})")
    assert _recovered(recovering.emitted) == [
        ("INFO", f"Source {url} recovered after {len(asked_for)} failures")
    ]


@pytest.mark.asyncio
async def test_a_healthy_source_logs_no_recovery(tmp_path: Path, git_origin: GitOrigin) -> None:
    """A fetch of a source that never failed logs no "recovered" line."""
    fetcher = _fetcher(tmp_path / "base", _source(git_origin.url))
    await fetcher.fetch_and_notify_on_changes()  # clones
    git_origin.commit("master")

    with capture_records() as logs:
        await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert _recovered(logs.emitted) == []


# --- a missing branch -------------------------------------------------------------


def test_a_missing_branch_logs_one_error_until_it_is_found_again(
    tmp_path: Path, emitted: _Emitted
) -> None:
    """ERROR, then DEBUG, each counted; INFO once found; an ERROR when it goes again.

    Per branch of the clone, outside a sync pass (a PUT's sync, a refresh).

    Mutation: not dropping the branch when found logs its next absence at
    DEBUG; keying the record on the source alone logs the other branch at
    DEBUG.
    """
    url = "https://git.example.com/org/policy.git"
    gone = GitPolicyFetcher(tmp_path, "s-gone", _source(url, "gone"))
    other = GitPolicyFetcher(tmp_path, "s-other", _source(url, "other"))

    with capture_records() as logs:
        gone._report_missing_branch()
        gone._report_missing_branch()
        other._report_missing_branch()
        gone._report_branch_found()
        gone._report_branch_found()
        gone._report_missing_branch()

    assert [
        (r["level"].name, r["message"])
        for r in logs.emitted
        if r["message"].startswith((_MISSING_LINE, "Found target branch"))
    ] == [
        ("ERROR", f"{_MISSING_LINE}gone ({url})"),
        ("DEBUG", f"{_MISSING_LINE}gone ({url})"),
        ("ERROR", f"{_MISSING_LINE}other ({url})"),
        ("INFO", f"Found target branch on remote again: gone ({url})"),
        ("ERROR", f"{_MISSING_LINE}gone ({url})"),
    ]
    assert [metric for metric, _ in emitted if metric == _MISSING_METRIC] == [_MISSING_METRIC] * 4


@pytest.mark.asyncio
async def test_a_sync_whose_fetch_did_not_reach_the_remote_reports_no_missing_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_origin: GitOrigin, emitted: _Emitted
) -> None:
    """A branch the clone lacks says nothing of the remote when the sync's fetch never reached it.

    Outside a sync pass: a branch pushed after the clone, whose sync's fetch
    failed on this server (a host name that could not be looked up), is not
    counted or logged as missing on the remote. Nothing is recorded either,
    so the next sync, whose fetch brings the branch, logs no "found again".

    Mutation: reporting the branch whatever the sync's fetch ended in logs an
    ERROR, counts it, and logs "found again" for a branch the remote always had.
    """
    base = tmp_path / "base"
    await _fetcher(base, _source(git_origin.url)).fetch_and_notify_on_changes()  # clones
    git_origin.branch("later")
    later = GitPolicyFetcher(
        base, "s-later", _source(git_origin.url, "later"), callbacks=RecordedUpdates()
    )
    real_cli_fetch = git_fetcher.cli_fetch

    async def failed_here(*_args: object, on_gone: OnGone, **_kwargs: object) -> None:
        on_gone(_OP_FAILED)
        msg = "fatal: could not look up the remote's host name"
        raise GitCliLocalError(128, msg)

    monkeypatch.setattr(git_fetcher, "cli_fetch", failed_here)
    with capture_records() as unread:
        await later.fetch_and_notify_on_changes()
    monkeypatch.setattr(git_fetcher, "cli_fetch", real_cli_fetch)
    with capture_records() as read:
        await later.fetch_and_notify_on_changes()

    assert git_op_failures(emitted) == [{"op": "fetch", "reason": "local"}]
    assert _levels(unread.emitted, _MISSING_LINE) == []
    assert [metric for metric, _ in emitted if metric == _MISSING_METRIC] == []
    assert _levels(read.emitted, "Found target branch") == []
    assert updates_of(later) == [(None, str(git_origin.repo.references["refs/heads/later"].target))]


@pytest.mark.asyncio
async def test_a_sync_whose_stand_in_failed_reports_no_missing_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_origin: GitOrigin, emitted: _Emitted
) -> None:
    """A refresh whose fetch another's stood in for, which the remote refused, read nothing of it.

    Outside a sync pass, with the backoff off: the branch, pushed after the
    clone, is not counted or logged as missing on the remote; the refresh's
    own fetch once more brings it.

    Mutation: reporting the branch after a failed stand-in logs an ERROR and
    counts it for a branch the remote has.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_BACKOFF_BASE_SECONDS", 0.0)
    base = tmp_path / "base"
    await _fetcher(base, _source(git_origin.url)).fetch_and_notify_on_changes()  # clones
    git_origin.branch("later")
    first, second = (
        GitPolicyFetcher(base, scope, _source(git_origin.url, "later"), callbacks=RecordedUpdates())
        for scope in ("s-first", "s-second")
    )
    asked = dt.datetime.now(dt.UTC)
    real_cli_fetch = git_fetcher.cli_fetch

    async def refused(*_args: object, on_gone: OnGone, **_kwargs: object) -> None:
        on_gone(_OP_FAILED)
        raise GitCliError(128, "fatal: remote error: refused for the test")

    monkeypatch.setattr(git_fetcher, "cli_fetch", refused)
    with pytest.raises(GitCliError):
        await first.fetch_and_notify_on_changes(force_fetch=True, req_time=asked)
    monkeypatch.setattr(git_fetcher, "cli_fetch", real_cli_fetch)
    with capture_records() as logs:
        await second.fetch_and_notify_on_changes(force_fetch=True, req_time=asked)

    assert _levels(logs.emitted, _MISSING_LINE) == []
    assert [metric for metric, _ in emitted if metric == _MISSING_METRIC] == []
    assert updates_of(second) == [
        (None, str(git_origin.repo.references["refs/heads/later"].target))
    ]


@pytest.mark.asyncio
async def test_a_pass_forgets_a_missing_branch_no_scope_is_on_any_more(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    """A scope made later on a branch no stored scope was on any more logs its absence at ERROR.

    The repository's other scope keeps the source alive. A sync pass keeps
    what was logged of a missing branch while a stored scope is still on it
    (DEBUG), and forgets it once none is.

    Mutation: keeping the record for as long as the source lives logs the
    later scope's first absence at DEBUG; forgetting a branch a stored scope
    is still on logs the pass's line at ERROR.
    """
    store = ScopeStore(
        Scope(scope_id=scope_id, policy=_source(git_origin.url, branch))
        for scope_id, branch in (("s-master", "master"), ("s-gone", "gone"), ("s-also", "gone"))
    )
    service = ScopesService(
        base_dir=tmp_path / "opal",
        scopes=cast(ScopeRepository, store),
        pubsub_endpoint=cast(PubSubEndpoint, RecordingPubSub()),
    )
    await service.sync_scope(scope_id="s-master")  # clones
    with capture_records() as first:
        await service.sync_scope(scope_id="s-gone")
    del store.scopes["s-gone"]
    with capture_records() as still_on_it:
        await service.sync_scopes()
    del store.scopes["s-also"]
    await service.sync_scopes()
    store.scopes["s-later"] = Scope(scope_id="s-later", policy=_source(git_origin.url, "gone"))
    with capture_records() as later:
        await service.sync_scope(scope_id="s-later")

    assert _levels(first.emitted, _MISSING_LINE) == ["ERROR"]
    assert _levels(still_on_it.emitted, _MISSING_LINE) == ["DEBUG"]
    assert _levels(later.emitted, _MISSING_LINE) == ["ERROR"]


def test_a_missing_branch_of_a_required_repository_is_an_error_every_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "https://git.example.com/required.git"
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [url])
    fetcher = GitPolicyFetcher(tmp_path, "s", _source(url, "gone"))

    with capture_records() as logs:
        fetcher._report_missing_branch()
        fetcher._report_missing_branch()

    assert _levels(logs.emitted, _MISSING_LINE) == ["ERROR", "ERROR"]
