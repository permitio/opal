"""A scope's branch whose history was rewritten (a force push) is logged and counted.

It is logged and counted as the policy repository's branch is.

The policy repository's tracker logs a WARNING and counts
``opal_server.policy_repo.history_rewritten`` when a fetch brings a head that
does not follow the head it had (branch_tracker_test). A scope's sync follows
such a push too, and says so the same way: one WARNING that names the branch
and both heads, and the same count, tagged ``repo:scope``, however many scopes
are on the branch. A head that follows
the old one is no rewrite, and neither is a move of the scope to another
branch of its repository, whose head follows nothing the scope had.

Real git: a bare remote the test pushes to, and a scope fetcher syncing it
(git_repack_test's _ScopeRepo).
"""

from collections.abc import Iterator
from pathlib import Path
from typing import override

import pygit2
import pytest
from opal_common.monitoring import metrics
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.tests.log_capture import CapturedRecords, capture_records
from opal_server import git_fetcher
from opal_server.git_fetcher import GitPolicyFetcher, PolicyFetcherCallbacks
from opal_server.tests.conftest import GitOrigin
from opal_server.tests.git_repack_test import _SIG, _ScopeRepo
from opal_server.tests.scope_fakes import git_scope
from opal_server.tests.scope_leader import Leader

_METRIC = "opal_server.policy_repo.history_rewritten"


@pytest.fixture(autouse=True)
def _clean_fetcher_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No repack due from another test's clones, and no cached handle kept."""
    monkeypatch.setattr(git_fetcher, "_repacks_due", {})
    GitPolicyFetcher.reset_caches()
    yield
    GitPolicyFetcher.reset_caches()


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, str] | None]]:
    """The history_rewritten counts sent through the metrics facade."""
    calls: list[tuple[str, dict[str, str] | None]] = []
    real = metrics.increment

    def _increment(name: str, tags: dict[str, str] | None = None) -> None:
        if name == _METRIC:
            calls.append((name, tags))
        else:
            real(name, tags=tags)

    monkeypatch.setattr(metrics, "increment", _increment)
    return calls


def _rewritten(captured: CapturedRecords) -> list[str]:
    return [
        r["message"]
        for r in captured.deployed
        if r["level"].name == "WARNING" and "rewritten" in r["message"]
    ]


def _commit_on(scope: _ScopeRepo, content: str, parents: list[pygit2.Oid]) -> pygit2.Oid:
    """A commit in the scope's remote that no branch names yet."""
    remote = scope.remote
    builder = remote.TreeBuilder()
    builder.insert("policy.rego", remote.create_blob(content.encode()), pygit2.enums.FileMode.BLOB)
    return remote.create_commit(None, _SIG, _SIG, content, builder.write(), parents)


def _local_head(scope: _ScopeRepo) -> str:
    repo = pygit2.Repository(str(scope.clone_path))
    try:
        return str(repo.lookup_reference("refs/heads/scopes/s1").target)
    finally:
        repo.free()


@pytest.mark.asyncio
@pytest.mark.parametrize("new_commit", [True, False], ids=["replaced", "dropped"])
async def test_a_force_push_is_logged_and_counted_once(
    tmp_path: Path, counted: list[tuple[str, dict[str, str] | None]], *, new_commit: bool
) -> None:
    """A force push of the scope's branch is followed, logged once, and counted once.

    A force push that replaces the scope's head with a new commit on an
    earlier one, or drops it: the scope follows the new head, one WARNING
    names the branch and both heads, and the rewrite is counted once.
    """
    scope = _ScopeRepo(tmp_path, "s1")
    await scope.sync()  # the clone
    base = scope.tip
    assert base is not None
    old_tip = await scope.push_and_sync()
    if new_commit:
        new_tip = str(scope.force_push(onto=base))
    else:
        scope.remote.references["refs/heads/master"].set_target(base)
        new_tip = str(base)

    with capture_records() as captured:
        await scope.sync_pass()

    assert scope.notified[-1][:2] == (old_tip, new_tip)
    assert _local_head(scope) == new_tip
    lines = _rewritten(captured)
    assert len(lines) == 1, lines
    assert lines[0].startswith("The history of branch 'master' "), lines[0]
    assert old_tip in lines[0], lines[0]
    assert new_tip in lines[0], lines[0]
    assert counted == [(_METRIC, {"repo": "scope"})]

    with capture_records() as captured:
        await scope.sync_pass()  # nothing new: the scope is at the new head

    assert _rewritten(captured) == []
    assert len(counted) == 1


@pytest.mark.asyncio
async def test_a_force_push_on_many_scopes_is_logged_and_counted_once(
    tmp_path: Path, git_origin: GitOrigin, counted: list[tuple[str, dict[str, str] | None]]
) -> None:
    """Every scope's clients are told; the history is walked for the first scope alone.

    A push back to the first head, and the same force push again, are rewrites of their own.
    """
    scope_ids = [f"s{n}" for n in range(50)]
    leader = Leader(tmp_path / "base", [git_scope(s, git_origin.url, "master") for s in scope_ids])
    old = git_origin.commit()
    await leader.service.sync_scopes()
    base = git_origin.repo[old].peel(pygit2.Commit).parent_ids[0]
    git_origin.repo.references.create("refs/heads/rewritten", base)
    new = git_origin.commit("rewritten")

    for n, head in enumerate((new, old, new), start=1):
        git_origin.repo.references["refs/heads/master"].set_target(head)
        del leader.clients.notices[:]
        with capture_records() as captured:
            await leader.service.sync_scopes()

        assert sorted(leader.clients.notices) == sorted((s, head) for s in scope_ids)
        assert len(_rewritten(captured)) == 1, _rewritten(captured)
        assert counted == [(_METRIC, {"repo": "scope"})] * n


@pytest.mark.asyncio
async def test_pushes_that_follow_the_head_are_no_rewrite(
    tmp_path: Path, counted: list[tuple[str, dict[str, str] | None]]
) -> None:
    scope = _ScopeRepo(tmp_path, "s1")

    with capture_records() as captured:
        await scope.sync()  # the clone: the scope had no head before it
        first = await scope.push_and_sync()
        second = await scope.push_and_sync()

    assert scope.notified[-1][:2] == (first, second)
    assert _rewritten(captured) == []
    assert counted == []


def _fetcher_on(
    scope: _ScopeRepo, branch: str
) -> tuple[GitPolicyFetcher, list[tuple[str | None, str]]]:
    """A fetcher for the same scope on another branch of its repository: the sync of a repoint."""
    notified: list[tuple[str | None, str]] = []

    class _Recorder(PolicyFetcherCallbacks):
        @override
        async def on_update(self, old_head: str | None, head: str) -> None:
            notified.append((old_head, head))

    fetcher = GitPolicyFetcher(
        base_dir=Path(scope.fetcher._base_dir).parent,
        scope_id="s1",
        source=GitPolicyScopeSource(
            source_type="git",
            url=scope.fetcher._source.url,
            branch=branch,
            auth=NoAuthData(),
        ),
        callbacks=_Recorder(),
    )
    assert fetcher._repo_path == scope.clone_path
    return fetcher, notified


@pytest.mark.asyncio
async def test_a_move_to_another_branch_is_no_rewrite(
    tmp_path: Path, counted: list[tuple[str, dict[str, str] | None]]
) -> None:
    """The first sync on a scope's new branch is no rewrite; a force push of that branch later is.

    The scope's local branch holds the head of the branch it was on; the
    first sync on its new branch moves it to a head that does not follow
    that one.
    """
    scope = _ScopeRepo(tmp_path, "s1")
    await scope.sync()
    master_tip = await scope.push_and_sync()
    other_root = _commit_on(scope, "package other\n", [])
    scope.remote.references.create("refs/heads/other", other_root)
    other_tip = _commit_on(scope, "package other\n# 2\n", [other_root])
    scope.remote.references["refs/heads/other"].set_target(other_tip)
    moved, notified = _fetcher_on(scope, "other")

    with capture_records() as captured:
        await moved.fetch_and_notify_on_changes(force_fetch=True)

    assert notified == [(master_tip, str(other_tip))]
    assert _rewritten(captured) == []
    assert counted == []

    rewritten = _commit_on(scope, "package other\n# 3\n", [other_root])
    scope.remote.references["refs/heads/other"].set_target(rewritten)
    with capture_records() as captured:
        await moved.fetch_and_notify_on_changes(force_fetch=True)

    assert notified[-1] == (str(other_tip), str(rewritten))
    assert len(_rewritten(captured)) == 1
    assert counted == [(_METRIC, {"repo": "scope"})]


@pytest.mark.asyncio
async def test_an_old_head_the_clone_cannot_read_is_reported_and_passed(
    tmp_path: Path, counted: list[tuple[str, dict[str, str] | None]]
) -> None:
    """A local branch naming a commit the clone lacks is logged at WARNING and counted as nothing.

    A local branch naming a commit the clone does not have (a damaged
    clone): whether the branch was rewritten cannot be told. The sync logs
    that at WARNING, counts nothing, and still moves the scope on.

    git's fetch refuses such a clone, so the sync is one that needs no
    fetch: the head it is told of is in the clone already.
    """
    scope = _ScopeRepo(tmp_path, "s1")
    await scope.sync()
    new_tip = await scope.push_and_sync()
    missing = "1" * 40
    ref = scope.clone_path / ".git" / "refs" / "heads" / "scopes" / "s1"
    ref.parent.mkdir(parents=True, exist_ok=True)
    ref.write_text(f"{missing}\n")

    with capture_records() as captured:
        await scope.fetcher.fetch_and_notify_on_changes(hinted_hash=new_tip)

    assert scope.notified[-1][:2] == (missing, new_tip)
    assert _local_head(scope) == new_tip
    [line] = [
        r["message"]
        for r in captured.deployed
        if r["level"].name == "WARNING" and "head" in r["message"]
    ]
    assert line.startswith("Could not tell whether"), line
    assert missing in line, line
    assert new_tip in line, line
    assert counted == []
