"""Scopes mode logs one INFO line per incremental policy push.

The kept line is ``NewCommitsCallbacks.trigger_notification``'s "Triggering
policy update for scope", logged once per publish by each pod leader. The other
lines of the push chain are DEBUG; their WARN/ERROR siblings keep their level.

The exactly-one-INFO tests cover a ``sync_scope`` force-fetch (a refresh
without a hint, through ``on_update``) and ``sync_scopes`` (refresh-all, the
periodic poll), which adds its one per-pass line. Other paths keep their own
INFO lines: a scope's first sync, a hinted refresh and fetch anomalies. "INFO"
means OPAL's own loggers; third-party loggers are excluded.
"""

import datetime as dt
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import git
import pygit2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastapi_websocket_pubsub import PubSubEndpoint
from loguru import logger
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import capture_records, starting_with
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.service import NewCommitsCallbacks, ScopesService
from opal_server.tests.scope_fakes import DisabledAuthenticator as FakeAuthenticator
from opal_server.tests.scope_fakes import ReadOnlyScopeStore as FakeScopeRepository
from opal_server.tests.scope_fakes import RecordingPubSub

if TYPE_CHECKING:
    from collections.abc import Iterator

    from opal_common.authentication.deps import JWTAuthenticator
    from opal_server.scopes.scope_repository import ScopeRepository

# These syncs fetch real local origins with git.
SCOPE_ID = "s1"
AUTHOR = git.Actor("test", "test@example.com")


def _source(
    url: str = "https://git.example.com/org/policy.git", *, poll_updates: bool = False
) -> GitPolicyScopeSource:
    return GitPolicyScopeSource(
        source_type="git", url=url, auth=NoAuthData(), poll_updates=poll_updates
    )


def _opal_records(records: list[dict[str, Any]], level: str) -> list[dict[str, Any]]:
    return [
        r
        for r in records
        if r["level"].name == level and r["name"].startswith(("opal_server", "opal_common"))
    ]


def _now() -> dt.datetime:
    """The time as the fetcher stamps its fetches: in UTC."""
    return dt.datetime.now(dt.UTC)


def _commit(repo: git.Repo, relpath: str, contents: str) -> git.Commit:
    assert repo.working_tree_dir is not None
    path = Path(repo.working_tree_dir) / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents)
    repo.index.add([relpath])
    return repo.index.commit(f"update {relpath}", author=AUTHOR, committer=AUTHOR)


@pytest.fixture
def clear_fetcher_caches() -> Iterator[None]:
    def clear() -> None:
        GitPolicyFetcher.repos.clear()
        GitPolicyFetcher.repo_locks.clear()
        GitPolicyFetcher.repos_last_fetched.clear()
        GitPolicyFetcher.source_backoff.clear()

    clear()
    yield
    clear()


@pytest.fixture
def scope_clone(tmp_path: Path) -> tuple[GitPolicyScopeSource, git.Repo]:
    """A repo where NewCommitsCallbacks looks for the scope's clone."""
    source = _source()
    repo = git.Repo.init(GitPolicyFetcher.repo_clone_path(tmp_path, source))
    return source, repo


@pytest.mark.asyncio
async def test_push_with_no_tracked_files_warns_and_does_not_publish(
    tmp_path: Path, scope_clone: tuple[GitPolicyScopeSource, git.Repo]
) -> None:
    source, repo = scope_clone
    old = _commit(repo, "README.txt", "one\n")
    new = _commit(repo, "README.txt", "two\n")
    pubsub = RecordingPubSub()
    callbacks = NewCommitsCallbacks(tmp_path, SCOPE_ID, source, cast("PubSubEndpoint", pubsub))

    with capture_records() as logs:
        await callbacks.on_update(old.hexsha, new.hexsha)

    assert pubsub.published == []
    assert starting_with(logs.emitted, f"scope '{SCOPE_ID}': Found new commits")
    [warning] = starting_with(
        logs.emitted, "new commits detected but no tracked files were affected"
    )
    assert warning["level"].name == "WARNING"
    assert warning["message"] == (
        f"new commits detected but no tracked files were affected: '{old.hexsha}' -> '{new.hexsha}'"
    )
    # Serialized output carries both commits on the warning's extra.
    assert warning["extra"]["old_commit"].hexsha == old.hexsha
    assert warning["extra"]["new_commit"].hexsha == new.hexsha
    # "Found new commits" is DEBUG, so the scope travels on the warning's
    # extra, which serialized output carries; the default plaintext format
    # prints only the message.
    assert warning["extra"]["scope_id"] == SCOPE_ID
    assert not starting_with(logs.emitted, "Triggering policy update")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("clone_state", "error_prefix"),
    [
        ("missing", f"on_update({SCOPE_ID}) was triggered, but repo path is not found"),
        ("not a repo", "Got exception for repo in path"),
    ],
    ids=["missing", "not-a-repo"],
)
async def test_on_update_error_lines_stay_error(
    tmp_path: Path, clone_state: str, error_prefix: str
) -> None:
    source = _source()
    if clone_state == "not a repo":
        GitPolicyFetcher.repo_clone_path(tmp_path, source).mkdir(parents=True)
    pubsub = RecordingPubSub()
    callbacks = NewCommitsCallbacks(tmp_path, SCOPE_ID, source, cast("PubSubEndpoint", pubsub))

    with capture_records() as logs:
        await callbacks.on_update("a" * 40, "b" * 40)

    assert pubsub.published == []
    assert starting_with(logs.emitted, f"scope '{SCOPE_ID}': Found new commits")
    [error] = starting_with(logs.emitted, error_prefix)
    assert error["level"].name == "ERROR"


@pytest.mark.asyncio
@pytest.mark.usefixtures("clear_fetcher_caches")
async def test_sync_scope_incremental_push_logs_exactly_one_info_line(tmp_path: Path) -> None:
    """End to end from sync_scope on the incremental force-fetch path.

    End to end from sync_scope on the incremental force-fetch path (repo
    found, fetched, new commits): a new INFO anywhere on it would show up.
    """
    remote = git.Repo.init(tmp_path / "remote", initial_branch="main")
    _commit(remote, "policy/a.rego", "package a\n")
    pubsub = RecordingPubSub()
    scope = Scope(scope_id=SCOPE_ID, policy=_source(url=str(tmp_path / "remote")))
    service = ScopesService(
        base_dir=tmp_path / "opal",
        scopes=cast("ScopeRepository", FakeScopeRepository([scope])),
        pubsub_endpoint=cast("PubSubEndpoint", pubsub),
    )
    await service.sync_scope(scope_id=SCOPE_ID)  # clones; the first sync
    assert len(pubsub.published) == 1
    _commit(remote, "policy/a.rego", "package a\n\ndefault allow := false\n")
    # Taken after the clone, so the refresh is newer than the last fetch.
    req_time = _now()

    with capture_records() as logs:
        await service.sync_scope(scope_id=SCOPE_ID, force_fetch=True, req_time=req_time)

    assert len(pubsub.published) == 2
    [info] = _opal_records(logs.emitted, "INFO")
    assert info["message"].startswith(f"Triggering policy update for scope {SCOPE_ID}")
    assert _opal_records(logs.emitted, "WARNING") == []
    assert _opal_records(logs.emitted, "ERROR") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("only_poll_updates", [False, True], ids=["refresh-all", "periodic-poll"])
@pytest.mark.usefixtures("clear_fetcher_caches")
async def test_sync_scopes_push_logs_the_pass_line_and_one_info_line(
    tmp_path: Path, *, only_poll_updates: bool
) -> None:
    """Refresh-all and the periodic poll go through sync_scopes, with one INFO per push.

    Refresh-all and the periodic poll go through sync_scopes: one per-pass
    INFO line, the pass's fetch of the clone (a line kept for the 0.10
    rollout), then one "Triggering policy update" per pushed scope.
    """
    remote = git.Repo.init(tmp_path / "remote", initial_branch="main")
    _commit(remote, "policy/a.rego", "package a\n")
    source = _source(url=str(tmp_path / "remote"), poll_updates=True)
    pubsub = RecordingPubSub()
    service = ScopesService(
        base_dir=tmp_path / "opal",
        scopes=cast(
            "ScopeRepository", FakeScopeRepository([Scope(scope_id=SCOPE_ID, policy=source)])
        ),
        pubsub_endpoint=cast("PubSubEndpoint", pubsub),
    )
    await service.sync_scopes(only_poll_updates=only_poll_updates)  # clones
    assert len(pubsub.published) == 1
    _commit(remote, "policy/a.rego", "package a\n\ndefault allow := false\n")

    with capture_records() as logs:
        await service.sync_scopes(only_poll_updates=only_poll_updates)

    assert len(pubsub.published) == 2
    [pass_line, fetch, info] = _opal_records(logs.emitted, "INFO")
    assert pass_line["message"].startswith("OPAL Scopes: syncing 1 scopes")
    assert fetch["message"].startswith("Sync pass fetching ")
    assert info["message"].startswith(f"Triggering policy update for scope {SCOPE_ID}")
    assert _opal_records(logs.emitted, "WARNING") == []
    assert _opal_records(logs.emitted, "ERROR") == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("clear_fetcher_caches")
async def test_duplicate_refresh_logs_no_info_line(tmp_path: Path) -> None:
    """A refresh whose request predates the last fetch is skipped at DEBUG."""
    remote = git.Repo.init(tmp_path / "remote", initial_branch="main")
    _commit(remote, "policy/a.rego", "package a\n")
    scope = Scope(scope_id=SCOPE_ID, policy=_source(url=str(tmp_path / "remote")))
    service = ScopesService(
        base_dir=tmp_path / "opal",
        scopes=cast("ScopeRepository", FakeScopeRepository([scope])),
        pubsub_endpoint=cast("PubSubEndpoint", RecordingPubSub()),
    )
    # Back a second, so a coarse clock can't stamp the clone at the same time.
    req_time = _now() - dt.timedelta(seconds=1)
    await service.sync_scope(scope_id=SCOPE_ID)  # clones; records the fetch time

    with capture_records() as logs:
        await service.sync_scope(scope_id=SCOPE_ID, force_fetch=True, req_time=req_time)

    [fetched] = starting_with(logs.emitted, "Repo was fetched after refresh request")
    assert fetched["level"].name == "DEBUG"
    assert not starting_with(logs.emitted, "Fetching remote")
    assert _opal_records(logs.emitted, "INFO") == []


def test_refresh_scope_line_is_debug_and_still_publishes(tmp_path: Path) -> None:
    repo = cast(
        "ScopeRepository", FakeScopeRepository([Scope(scope_id=SCOPE_ID, policy=_source())])
    )
    pubsub = RecordingPubSub()
    # The refresh route publishes through the router's endpoint; the service's is not used.
    service = ScopesService(base_dir=tmp_path, scopes=repo, pubsub_endpoint=PubSubEndpoint())
    authenticator = cast("JWTAuthenticator", FakeAuthenticator())
    app = FastAPI()
    app.include_router(
        init_scope_router(repo, authenticator, cast("PubSubEndpoint", pubsub), service),
        prefix="/scopes",
    )

    with capture_records() as logs:
        logger.info("deployed-level control")
        response = TestClient(app).post(f"/scopes/{SCOPE_ID}/refresh")

    assert response.status_code == 200
    [(topic, data)] = pubsub.published
    assert topic == opal_server_config.POLICY_REPO_WEBHOOK_TOPIC
    assert data["scope_id"] == SCOPE_ID
    assert data["force_fetch"] is True
    [line] = starting_with(logs.emitted, f"Refresh scope: {SCOPE_ID}")
    assert line["level"].name == "DEBUG"
    assert starting_with(logs.deployed, "deployed-level control")
    assert not starting_with(logs.deployed, "Refresh scope:")


@pytest.mark.asyncio
@pytest.mark.usefixtures("clear_fetcher_caches")
async def test_already_fetched_line_is_debug_and_missing_branch_line_stays_info(
    tmp_path: Path,
) -> None:
    source = _source()
    fetcher = GitPolicyFetcher(tmp_path, SCOPE_ID, source)
    req_time = _now()
    GitPolicyFetcher.repos_last_fetched[GitPolicyFetcher.source_id(source)] = (
        req_time + dt.timedelta(seconds=1)
    )
    # Empty: no remote-tracking branch, so the target-branch check fetches.
    repo = pygit2.init_repository(str(tmp_path / "clone"))

    with capture_records() as logs:
        should_fetch = await fetcher._should_fetch(repo, force_fetch=True, req_time=req_time)

    # A fetch that started after the request already looked for the branch:
    # no second fetch, and both lines stay at DEBUG.
    assert should_fetch is False
    [fetched] = starting_with(logs.emitted, "Repo was fetched after refresh request")
    assert fetched["level"].name == "DEBUG"
    [coalesced] = starting_with(logs.emitted, "Target branch was not found")
    assert coalesced["level"].name == "DEBUG"
    assert not starting_with(logs.deployed, "Target branch was not found")
    assert not starting_with(logs.deployed, "Repo was fetched after refresh request")

    # No fetch since the request (an unforced sync, as a bundle request's is):
    # the missing branch is fetched, said at INFO.
    later = req_time + dt.timedelta(seconds=2)
    with capture_records() as logs:
        should_fetch = await fetcher._should_fetch(repo, req_time=later)

    assert should_fetch is True
    [missing] = starting_with(logs.emitted, "Target branch was not found")
    assert missing["level"].name == "INFO"
    assert starting_with(logs.deployed, "Target branch was not found")


@pytest.mark.asyncio
@pytest.mark.parametrize("from_a_bundle_request", [True, False])
@pytest.mark.usefixtures("clear_fetcher_caches")
async def test_a_coalesced_sync_of_a_missing_branch(
    tmp_path: Path, *, from_a_bundle_request: bool
) -> None:
    """The whole sync, not only _should_fetch.

    One a bundle request asked for (it honours the backoff) rides a later fetch and logs nothing at
    ERROR, since every server runs it once per request. Any other, a PUT's say, keeps the line: it
    is what reports a scope written with a wrong branch.

    Mutation: notifying regardless logs the ERROR in the first case; skipping
    for every sync loses it in the second.
    """
    # It warms one branch and syncs another on the same clone.
    remote = git.Repo.init(tmp_path / "remote", initial_branch="main")
    _commit(remote, "policy/a.rego", "package a\n")
    url = str(tmp_path / "remote")
    await GitPolicyFetcher(
        tmp_path / "opal", "warm", _source(url=url)
    ).fetch_and_notify_on_changes()  # clones
    missing = _source(url=url)
    missing.branch = "no-such-branch"
    fetcher = GitPolicyFetcher(tmp_path / "opal", SCOPE_ID, missing)
    asked = _now()
    GitPolicyFetcher.repos_last_fetched[fetcher._source_id] = asked + dt.timedelta(seconds=1)

    with capture_records() as logs:
        await fetcher.fetch_and_notify_on_changes(
            req_time=asked, honor_backoff=from_a_bundle_request
        )

    assert starting_with(logs.emitted, "Target branch was not found")
    errors = starting_with(logs.emitted, "Did not find target branch on remote")
    assert len(errors) == (0 if from_a_bundle_request else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fetched_after_by", "stood_in"),
    [(1, True), (-1, False)],
    ids=["fetch-after-the-request", "fetch-before-the-request"],
)
@pytest.mark.usefixtures("clear_fetcher_caches", "local_time_off_utc")
async def test_a_naive_req_time_is_read_as_local_time(
    tmp_path: Path, fetched_after_by: int, *, stood_in: bool
) -> None:
    """The scopes task passes req_time naive and local; the fetcher times its fetches in UTC.

    A fetch that started a second after the request stands in for the sync's own fetch,
    and one that started a second before it does not, in a zone east and west of UTC.

    Mutation: comparing the naive time as is raises TypeError; reading it as UTC
    gets one of the two cases wrong in each zone.
    """
    remote = git.Repo.init(tmp_path / "remote", initial_branch="main")
    _commit(remote, "policy/a.rego", "package a\n")
    url = str(tmp_path / "remote")
    await GitPolicyFetcher(
        tmp_path / "opal", "warm", _source(url=url)
    ).fetch_and_notify_on_changes()  # clones
    missing = _source(url=url)
    missing.branch = "no-such-branch"
    fetcher = GitPolicyFetcher(tmp_path / "opal", SCOPE_ID, missing)
    asked = dt.datetime.now(dt.UTC)
    GitPolicyFetcher.repos_last_fetched[fetcher._source_id] = asked + dt.timedelta(
        seconds=fetched_after_by
    )

    with capture_records() as logs:
        await fetcher.fetch_and_notify_on_changes(
            req_time=asked.astimezone().replace(tzinfo=None), honor_backoff=True
        )

    assert bool(starting_with(logs.emitted, "Target branch was not found in local clone, but")) == (
        stood_in
    )
    assert bool(starting_with(logs.emitted, "Target branch was not found in local clone, re-")) == (
        not stood_in
    )


def test_missing_branch_error_names_the_source_without_its_credential(tmp_path: Path) -> None:
    """Branches of two clones can share a name: the ERROR names the source, redacted."""
    source = _source(url="https://user:s3cret@git.example.com/org/policy.git")
    source.branch = "no-such-branch"
    fetcher = GitPolicyFetcher(tmp_path, SCOPE_ID, source)

    with capture_records() as logs:
        fetcher._report_missing_branch()

    [error] = starting_with(logs.emitted, "Did not find target branch on remote")
    assert error["level"].name == "ERROR"
    assert error["message"] == (
        "Did not find target branch on remote: no-such-branch "
        "(https://***@git.example.com/org/policy.git)"
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("clear_fetcher_caches")
async def test_hinted_hash_line_stays_info(tmp_path: Path) -> None:
    """A hinted commit absent from the clone triggers a fetch, at INFO."""
    remote = git.Repo.init(tmp_path / "remote", initial_branch="main")
    _commit(remote, "policy/a.rego", "package a\n")
    source = _source(url=str(tmp_path / "remote"))
    fetcher = GitPolicyFetcher(tmp_path / "opal", SCOPE_ID, source)
    await fetcher.fetch_and_notify_on_changes()  # clones
    clone = fetcher._get_repo()

    with capture_records() as logs:
        assert await fetcher._should_fetch(clone, hinted_hash="0" * 40) is True

    [hinted] = starting_with(logs.emitted, "Hinted commit hash was not found")
    assert hinted["level"].name == "INFO"
    assert starting_with(logs.deployed, "Hinted commit hash was not found")


@pytest.mark.asyncio
@pytest.mark.usefixtures("clear_fetcher_caches")
async def test_could_not_clone_line_stays_error(tmp_path: Path) -> None:
    """Clone failures stay ERROR: alerts key on this text at error status.

    The URL must not exist (an existing non-repo dir fails differently)
    and holds no ':' (which git reads as an SSH remote).
    """
    missing_remote = str(tmp_path / "no-such-remote")
    fetcher = GitPolicyFetcher(tmp_path / "opal", SCOPE_ID, _source(url=missing_remote))

    with capture_records() as logs:
        await fetcher.fetch_and_notify_on_changes()

    [error] = starting_with(logs.emitted, "Could not clone repo at")
    assert error["level"].name == "ERROR"
    assert starting_with(logs.deployed, "Could not clone repo at")
