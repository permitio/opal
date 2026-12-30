"""Which ``base_hash`` a scope's policy bundle is diffed from.

``GET /scopes/{scope_id}/policy?base_hash=`` returns the changes since the
commit the client already has. A scope's clone is shared by every scope of the
same repository, and holds every branch of it, so a commit is diffed from only
when ``base_hash`` is its full 40-character hash and it is in the history of
the scope's own branch head. Any other ``base_hash`` (a short hash, a branch
name, a revision expression, another branch's commit, a commit not in the
clone) gets the full bundle, which names nothing of other branches.

opal-client sends the ``hash`` of the last bundle it loaded: the full hash of
its scope's branch head, so it keeps getting diff bundles.

A client may hold a newer commit than the server it asks: one that another
server, whose clone was fetched later, served it. The route never answers
such a client with an older bundle (see "the route" below).
"""

import asyncio
import re
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import pygit2
import pytest
from opal_common.monitoring import metrics
from opal_common.retry_waits import MAX_RETRY_WAIT_SECONDS
from opal_common.schemas.policy import PolicyBundle
from opal_server import git_fetcher
from opal_server.config import opal_server_config
from opal_server.git_cli import drop_clone_lock, take_clone_lock
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes import api as scopes_api
from opal_server.tests import scope_policy_fresh_fetch_test as fresh_fetch
from opal_server.tests.conftest import GitHttpServer, GitOrigin
from opal_server.tests.git_cli_fetch_test import _fetcher, _source
from opal_server.tests.scope_policy_clone_wait_test import until
from opal_server.tests.scope_policy_fresh_fetch_test import (
    _SYNC,
    Emitted,
    _age_claims,
    _Bed,
    _bed,
    _claimed_branches,
    _cloned_an_hour_ago,
    _get,
    _get_held,
    _outcomes,
    _published,
    _shed_at_the_cap,
)
from starlette.requests import Request

if TYPE_CHECKING:
    from loguru import Record


# Fixtures of scope_policy_fresh_fetch_test, which the tests here take by name:
# _state is autouse here too.
_state = fresh_fetch._state
emitted = fresh_fetch.emitted
records = fresh_fetch.records

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


async def _clone(git_origin: GitOrigin, tmp_path: Path) -> tuple[GitPolicyFetcher, str, str, str]:
    """The master scope's fetcher, after a fetch, and the commits of the origin.

    Master has ``first`` and then ``head``; ``dev`` branched from ``first``
    and has ``dev_head`` with ``dev.rego``, which master does not have.
    """
    first = str(git_origin.repo.references["refs/heads/master"].target)
    dev_head = str(git_origin.repo.references["refs/heads/dev"].target)
    head = git_origin.commit("master", {"policy.rego": "package p\n# two\n"})
    fetcher = _fetcher(tmp_path / "base", _source(git_origin.url))
    await fetcher.fetch_and_notify_on_changes()
    return fetcher, first, head, dev_head


def _assert_full(bundle: PolicyBundle, head: str, *absent: str) -> None:
    assert bundle.hash == head
    assert bundle.old_hash is None
    assert bundle.deleted_files is None
    dumped = bundle.model_dump_json()
    for text in ("dev.rego", *absent):
        assert text not in dumped


@pytest.mark.asyncio
async def test_a_full_hash_from_the_scopes_own_history_gets_a_diff(
    git_origin: GitOrigin, tmp_path: Path
) -> None:
    fetcher, first, head, _ = await _clone(git_origin, tmp_path)

    bundle = fetcher.make_bundle(first)

    assert (bundle.old_hash, bundle.hash) == (first, head)
    assert [module.path for module in bundle.policy_modules] == ["policy.rego"]


@pytest.mark.asyncio
async def test_the_scopes_own_head_gets_an_empty_diff(
    git_origin: GitOrigin, tmp_path: Path
) -> None:
    fetcher, _, head, _ = await _clone(git_origin, tmp_path)

    bundle = fetcher.make_bundle(head)

    assert (bundle.old_hash, bundle.hash) == (head, head)
    assert bundle.policy_modules == []
    assert bundle.data_modules == []


@pytest.mark.asyncio
async def test_another_branch_s_commit_gets_the_full_bundle(
    git_origin: GitOrigin, tmp_path: Path
) -> None:
    """Diffed from, it would name that branch's head and its files."""
    fetcher, _, head, dev_head = await _clone(git_origin, tmp_path)

    _assert_full(fetcher.make_bundle(dev_head), head, dev_head)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name",
    [
        "origin/dev",
        "refs/remotes/origin/dev",
        "origin/feature/x",
        "dev",
        "origin/master",
        "HEAD",
        "HEAD~1",
        "origin/dev~0",
        "origin/dev^{commit}",
        ":/dev",
        "--all",
        "-n",
        "",
        " ",
        "x" * 10_000,
    ],
)
async def test_a_name_that_is_not_a_full_hash_gets_the_full_bundle(
    git_origin: GitOrigin, tmp_path: Path, name: str
) -> None:
    fetcher, _, head, dev_head = await _clone(git_origin, tmp_path)

    _assert_full(fetcher.make_bundle(name), head, dev_head)


@pytest.mark.asyncio
@pytest.mark.parametrize("length", [4, 7, 12, 39])
async def test_a_short_hash_gets_the_full_bundle(
    git_origin: GitOrigin, tmp_path: Path, length: int
) -> None:
    fetcher, first, head, dev_head = await _clone(git_origin, tmp_path)

    for commit in (first, dev_head):
        _assert_full(fetcher.make_bundle(commit[:length]), head, dev_head)


@pytest.mark.asyncio
async def test_a_hash_that_is_not_in_the_clone_gets_the_full_bundle(
    git_origin: GitOrigin, tmp_path: Path
) -> None:
    fetcher, first, head, dev_head = await _clone(git_origin, tmp_path)

    for base_hash in ("0" * 40, "f" * 40, first.upper(), first + "0", first + "^"):
        _assert_full(fetcher.make_bundle(base_hash), head, dev_head)


@pytest.mark.asyncio
async def test_a_hash_of_a_tree_or_a_file_gets_the_full_bundle(
    git_origin: GitOrigin, tmp_path: Path
) -> None:
    fetcher, _, head, dev_head = await _clone(git_origin, tmp_path)
    tree = git_origin.repo[head].tree
    for base_hash in (str(tree.id), str(tree["policy.rego"].id)):
        _assert_full(fetcher.make_bundle(base_hash), head, dev_head)


@pytest.mark.asyncio
async def test_the_hash_of_a_tag_object_gets_the_full_bundle(
    git_origin: GitOrigin, tmp_path: Path
) -> None:
    """A tag object's hash is not a commit's hash.

    A tag object's hash is not a commit's hash, also for a tag on a commit
    of the scope's own history.

    A scope's clone never fetches tags; these are made in it.
    """
    fetcher, first, head, dev_head = await _clone(git_origin, tmp_path)
    clone = GitPolicyFetcher.repo_clone_path(tmp_path / "base", _source(git_origin.url))
    repo = pygit2.Repository(str(clone))
    signature = pygit2.Signature("opal-test", "opal-test@example.com")
    commit_type = pygit2.enums.ObjectType.COMMIT
    tags = [
        repo.create_tag(name, target, commit_type, signature, "")
        for name, target in (("on-first", first), ("on-dev", dev_head))
    ]
    repo.free()

    for tag in tags:
        _assert_full(fetcher.make_bundle(str(tag)), head, dev_head)


@pytest.mark.asyncio
async def test_a_head_a_force_push_took_off_the_branch_gets_the_full_bundle(
    git_origin: GitOrigin, tmp_path: Path
) -> None:
    """A client's commit a force push took off the branch gets the full bundle once.

    That commit is no longer in the branch's history.
    """
    fetcher, first, old_head, dev_head = await _clone(git_origin, tmp_path)
    git_origin.repo.references["refs/heads/master"].set_target(first)
    new_head = git_origin.commit("master", {"policy.rego": "package p\n# three\n"})
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    _assert_full(fetcher.make_bundle(old_head), new_head, old_head, dev_head)


# --- the route: a base_hash this server's clone has not reached ---------------
#
# GET /scopes/{scope_id}/policy?base_hash= from a client that holds a newer
# commit than this server's clone: one the clone does not have, or one its
# branch head is in the history of. Real clones of an origin served over HTTP,
# with this test as every server's leader (scope_policy_fresh_fetch_test).


def _history(origin: GitOrigin, commit: str) -> set[str]:
    """The commits in the history of ``commit`` in the origin, without it."""
    return {str(c.id) for c in origin.repo.walk(pygit2.Oid(hex=commit))} - {commit}


def _clone_head(bed: _Bed) -> str:
    """The commit the clone's remote-tracking ref of the scope's branch names."""
    repo = pygit2.Repository(str(bed.clone))
    try:
        return str(repo.lookup_reference("refs/remotes/origin/master").target)
    finally:
        repo.free()


@pytest.mark.parametrize("wait", [0.0, 0.3])
@pytest.mark.asyncio
async def test_a_base_hash_ahead_of_the_clone_never_gets_an_older_bundle(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    monkeypatch: pytest.MonkeyPatch,
    *,
    wait: float,
) -> None:
    """A client ahead of this server's clone, which no fetch brings up, keeps its commit.

    The clone is at H1 and the origin at H2, a child of H1; the client
    holds H2, from a server whose clone was fetched later. No fetch on this
    server brings H2 within the wait: the client keeps H2. The wait is 10
    seconds with a shorter setting too, and with one of 0: that one is for
    clients that can be served the older policy.

    Mutation: building the bundle without waiting serves the full bundle of
    H1, and the client goes back to it.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS", wait)
    bed, origin, _ = await _bed(tmp_path, git_http, make_origin)
    new = origin.commit("master")

    r, held = await _get_held(bed, base_hash=new)

    assert held == pytest.approx(10.0)
    if r.status_code == 200:
        assert r.json()["hash"] not in _history(origin, new)
    assert r.status_code == 503, r.text
    assert r.headers["Retry-After"] == "5"
    assert _published(bed) == [_SYNC]
    assert _outcomes(emitted) == ["timeout"]
    # The leader tells the scope's clients once a fetch from after this request worked.
    await until(lambda: bed.leader.refused)
    named = [(note["scope_ids"], note["ahead"]) for note in bed.leader.refused]
    assert named == [(["live"], True)]


def _assert_empty_diff_at(r: httpx.Response, commit: str) -> None:
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["old_hash"], body["hash"]) == (commit, commit)
    assert body["policy_modules"] == []
    assert body["data_modules"] == []


def _assert_full_at(r: httpx.Response, commit: str) -> None:
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["old_hash"], body["hash"]) == (None, commit)
    assert [module["path"] for module in body["policy_modules"]] == ["policy.rego"]


@pytest.mark.asyncio
async def test_a_base_hash_ahead_of_the_clone_is_a_503_when_the_fetch_fails(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
) -> None:
    """The origin refuses the fetch: the client keeps its commit and is told to retry.

    The origin refuses the fetch: the client keeps the commit it has, and
    is told to retry, as soon as the fetch has failed.
    """
    bed, origin, _ = await _bed(tmp_path, git_http, make_origin)
    new = origin.commit("master")
    git_http.error = "refused for the test"
    bed.leader.on_publish = bed.sync_after(0.0)

    r = await _get(bed, base_hash=new)

    assert r.status_code == 503, r.text
    assert r.headers["Retry-After"] == "5"
    assert _outcomes(emitted) == ["failed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("base", ["force_pushed", "foreign"])
async def test_every_client_holding_a_commit_a_fetch_showed_gone_gets_the_full_bundle(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    base: str,
) -> None:
    """After a scope moves to another repository, its clients get the full bundle.

    After a PUT /scopes moves a scope to another repository, every client
    of it holds a commit the new clone does not have. The first request asks
    for a fetch, which shows that the branch does not hold that commit; a
    request with the same base_hash that takes that fetch after it started
    gets the full bundle too, without asking again. A commit pushed after
    that fetch started, which no request held before it, is not shown gone.

    Mutation: counting only a fetch that started after the request itself
    tells every client but the first to retry until the ask is older than
    the wait, and opal-client keeps the old repository's policy after five
    attempts.
    """
    bed, origin, first = await _bed(tmp_path, git_http, make_origin)
    gone = origin.commit("master")
    origin.repo.references["refs/heads/master"].set_target(first)
    head = origin.commit("master")
    bed.leader.on_publish = bed.sync_after(0.0)
    held = gone if base == "force_pushed" else "f" * 40

    _assert_full_at(await _get(bed, base_hash=held), head)
    _assert_full_at(await _get(bed, base_hash=held), head)
    newer = origin.commit("master")
    _assert_told_to_retry(await _get(bed, base_hash=newer))

    assert _published(bed) == [_SYNC]
    assert _outcomes(emitted) == ["fetched"] * 3


@pytest.mark.asyncio
async def test_a_branch_a_force_push_moved_back_gets_the_full_bundle_after_one_fetch(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
) -> None:
    """A branch force-pushed back to an older head waits for a fetch, then gets the full bundle.

    The clone has the client's commit, and its branch head is in that
    commit's history: the branch was force-pushed back to that head. The
    request waits for a fetch, as for a head that is merely behind, and then
    gets the full bundle of the branch's head.
    """
    bed, origin, first = await _bed(tmp_path, git_http, make_origin)
    gone = origin.commit("master")
    await bed.service.sync_scope(scope_id="live", force_fetch=True)
    origin.repo.references["refs/heads/master"].set_target(first)
    await bed.service.sync_scope(scope_id="live", force_fetch=True)
    _cloned_an_hour_ago(bed)
    assert _clone_head(bed) == first
    bed.leader.on_publish = bed.sync_after(0.0)

    r = await _get(bed, base_hash=gone)

    _assert_full_at(r, first)
    assert _published(bed) == [_SYNC]
    assert _outcomes(emitted) == ["fetched"]


@pytest.mark.asyncio
async def test_a_fetch_slower_than_the_wait_counts_for_opal_client_s_next_retry(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
) -> None:
    """A force push took the client's commit off the branch, and the fetch outlasts the wait.

    The client is told to retry, and the fetch ends after that. The client's retry, the longest
    wait of opal-client later, gets the full bundle, though the fetch it asks for outlasts its
    wait as well.

    Mutation: forgetting the first request once the wait is over answers every retry with a 503.
    """
    bed, origin, head = await _bed(tmp_path, git_http, make_origin)
    gone = origin.commit("master")
    origin.repo.references["refs/heads/master"].set_target(head)
    r, _ = await _get_held(bed, base_hash=gone)
    _assert_told_to_retry(r)
    await bed.service.sync_scope(scope_id="live", force_fetch=True)
    _age_claims(MAX_RETRY_WAIT_SECONDS)
    for held in scopes_api._ahead_first_held:
        scopes_api._ahead_first_held[held] -= MAX_RETRY_WAIT_SECONDS

    r, _ = await _get_held(bed, base_hash=gone)

    _assert_full_at(r, head)
    assert _published(bed) == [_SYNC, _SYNC]
    assert _outcomes(emitted) == ["timeout", "timeout"]


@pytest.mark.asyncio
async def test_a_head_behind_a_commit_the_clone_has_waits_for_the_fetch(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
) -> None:
    """Another scope's fetch brought the client's commit before the scope's branch moved to it.

    Another scope's fetch of the branch ``next`` brought H2 into the clone,
    before the scope's branch moved to H2 on the origin: the clone has the
    client's commit, and the scope's branch head is still H1, in its history.

    Mutation: waiting only for a commit the clone lacks serves the full
    bundle of H1.
    """
    bed, origin, first = await _bed(tmp_path, git_http, make_origin)
    origin.branch("next")
    new = origin.commit("next")
    other = _fetcher(tmp_path, _source(git_http.url("repo.git"), branch="next"))
    await other.fetch_and_notify_on_changes(force_fetch=True)
    origin.repo.references["refs/heads/master"].set_target(new)
    assert _clone_head(bed) == first
    bed.leader.on_publish = bed.sync_after(0.0)

    r = await _get(bed, base_hash=new)

    _assert_empty_diff_at(r, new)
    assert _published(bed) == [_SYNC]
    assert _outcomes(emitted) == ["fetched"]


@pytest.mark.asyncio
async def test_requests_ahead_of_the_clone_ride_one_sync_request(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
) -> None:
    bed, origin, _ = await _bed(tmp_path, git_http, make_origin)
    new = origin.commit("master")
    all_wait = asyncio.Event()

    async def leader(data: dict[str, Any]) -> None:
        await all_wait.wait()
        await bed.sync_after(0.0)(data)

    bed.leader.on_publish = leader

    async with bed.client() as client:
        requests = asyncio.gather(
            *(client.get("/scopes/live/policy", params={"base_hash": new}) for _ in range(5))
        )
        await until(lambda: scopes_api._clone_wait_inflight == 5)
        all_wait.set()
        answers = await requests
    await asyncio.gather(*bed.leader.tasks)

    for r in answers:
        _assert_empty_diff_at(r, new)
    assert _published(bed) == [_SYNC]
    assert _outcomes(emitted) == ["fetched"] * 5


@pytest.mark.asyncio
@pytest.mark.parametrize("base", ["head", "ancestor", "other_branch", "short"])
async def test_a_base_hash_the_clone_has_reached_is_answered_at_once(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    base: str,
) -> None:
    """Requests the clone can already answer are answered as before, with no wait.

    The clone's head is at or past the client's commit, or the commit is
    one the clone has off the branch's history (another branch's head), or
    not a full hash: answered as before, with no wait, though the origin has
    moved on.
    """
    bed, origin, first = await _bed(tmp_path, git_http, make_origin)
    head = origin.commit("master")
    await bed.service.sync_scope(scope_id="live", force_fetch=True)
    _cloned_an_hour_ago(bed)
    origin.commit("master")
    bases = {
        "head": head,
        "ancestor": first,
        "other_branch": str(origin.repo.references["refs/heads/dev"].target),
        "short": head[:12],
    }

    r = await _get(bed, base_hash=bases[base])

    assert r.status_code == 200, r.text
    body = r.json()
    expected_old = {"head": head, "ancestor": first}.get(base)
    assert (body["old_hash"], body["hash"]) == (expected_old, head)
    assert bed.leader.published == []
    assert _outcomes(emitted) == []


@pytest.mark.asyncio
async def test_with_the_wait_off_a_base_hash_ahead_is_served_what_the_fetch_brings(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OPAL_SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS=0 does not turn this wait off.

    Mutation: serving the clone at once, as a client with no policy is served
    then, sends the client back to the clone's older head.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS", 0)
    bed, origin, _ = await _bed(tmp_path, git_http, make_origin)
    new = origin.commit("master")
    bed.leader.on_publish = bed.sync_after(0.0)

    r = await _get(bed, base_hash=new)

    _assert_empty_diff_at(r, new)
    assert _published(bed) == [_SYNC]
    assert _outcomes(emitted) == ["fetched"]


# --- how the wait ends for a client ahead of the clone --------------------------
#
# Every way the wait can end without a fetch that started after the request
# leaves a client ahead of the clone the policy it holds, with a 503 and
# Retry-After, where a client with no policy is served what the clone holds
# (scope_policy_fresh_fetch_test).


def _assert_told_to_retry(r: httpx.Response) -> None:
    assert (r.status_code, r.headers.get("retry-after")) == (503, "5"), r.text


@pytest.mark.asyncio
@pytest.mark.parametrize("full", ["slots", "publishes"])
async def test_a_base_hash_ahead_of_the_clone_shed_by_the_wait_is_a_503_at_once(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    monkeypatch: pytest.MonkeyPatch,
    *,
    full: str,
) -> None:
    """With no wait slot free or too many publishes pending, the request does not wait.

    That is no slot of SCOPES_POLICY_CLONE_WAIT_MAX_INFLIGHT free, or too
    many sync requests still being published. With no slot free it still asks
    for the fetch that its client's next request is served by.

    Mutation: serving it what the clone holds, as such a request with no
    policy is served, sends the client back to the clone's older head.
    """
    if full == "slots":
        _shed_at_the_cap(monkeypatch)
    else:
        monkeypatch.setattr(scopes_api, "_BRANCH_REFRESH_PUBLISHES_MAX", 0)
    bed, origin, _ = await _bed(tmp_path, git_http, make_origin)
    new = origin.commit("master")

    r, held = await _get_held(bed, base_hash=new)

    assert held == 0
    _assert_told_to_retry(r)
    assert _published(bed) == ([_SYNC] if full == "slots" else [])
    assert _outcomes(emitted) == ["shed"]


@pytest.mark.asyncio
async def test_a_holder_s_request_ahead_of_the_clone_past_its_share_is_a_503_at_once(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A holder's second request past its share is told to retry; its first is served the fetch.

    Under a cap of 4 a holder's share is one slot (_wait_holder: with
    authentication off, the scope's). While its first request waits for the
    fetch, its second is past its share: it is told to retry before that
    fetch has run, and the first is served what the fetch brings.

    Mutation: serving it what the clone holds, as such a request with no
    policy is served, sends the client back to the clone's older head.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_MAX_INFLIGHT", 4)
    bed, origin, _ = await _bed(tmp_path, git_http, make_origin)
    new = origin.commit("master")
    second_answered = asyncio.Event()

    async def leader(data: dict[str, Any]) -> None:
        await second_answered.wait()
        await bed.sync_after(0.0)(data)

    bed.leader.on_publish = leader

    async with bed.client() as client:
        first = asyncio.ensure_future(client.get("/scopes/live/policy", params={"base_hash": new}))
        await until(lambda: scopes_api._clone_wait_inflight == 1)
        second = await client.get("/scopes/live/policy", params={"base_hash": new})
        second_answered.set()
        await first
    await asyncio.gather(*bed.leader.tasks)

    _assert_told_to_retry(second)
    _assert_empty_diff_at(first.result(), new)
    assert _published(bed) == [_SYNC]
    assert _outcomes(emitted) == ["shed", "fetched"]


@pytest.mark.asyncio
async def test_a_base_hash_ahead_of_the_clone_is_a_503_when_the_sync_is_not_published(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
) -> None:
    """The broadcaster refuses the sync request: the client keeps its commit, the claim goes back.

    The broadcaster refuses the sync request: the client keeps its commit,
    and the claim is given back, so that its retry asks again and is served
    what that fetch brings.

    Mutation: serving it what the clone holds, as such a request with no
    policy is served, sends the client back to the clone's older head.
    """
    bed, origin, _ = await _bed(tmp_path, git_http, make_origin)
    new = origin.commit("master")
    bed.leader.fail = True

    r = await _get(bed, base_hash=new)

    _assert_told_to_retry(r)
    assert _outcomes(emitted) == ["published_failed"]
    assert _claimed_branches() == []

    bed.leader.fail = False
    bed.leader.on_publish = bed.sync_after(0.0)

    r = await _get(bed, base_hash=new)

    _assert_empty_diff_at(r, new)
    assert _published(bed) == [_SYNC]
    assert _outcomes(emitted) == ["published_failed", "fetched"]


@pytest.mark.asyncio
async def test_a_base_hash_ahead_of_the_clone_is_a_503_at_once_while_the_source_fails(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
) -> None:
    """A source in its failure backoff publishes nothing, and the client is told to retry at once.

    A fetch of the branch failed within the wait before the request: the
    source is in its failure backoff, which a sync would honour, so nothing
    is published, and the client is told to retry at once.

    Mutation: serving it what the clone holds, as such a request with no
    policy is served, sends the client back to the clone's older head.
    """
    bed, origin, _ = await _bed(tmp_path, git_http, make_origin)
    new = origin.commit("master")
    git_fetcher._write_fetch_marks(
        bed.clone / ".git" / "opal-fetched",
        [git_fetcher._fetch_failed_mark_name("master")],
        time.time() - 1,
    )
    bed.leader.on_publish = bed.sync_after(0.0)

    r, held = await _get_held(bed, base_hash=new)

    assert held == 0
    _assert_told_to_retry(r)
    assert bed.leader.published == []
    assert _outcomes(emitted) == ["failed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("client", ["ahead", "no_policy"])
async def test_a_client_ahead_of_the_clone_that_hangs_up_gets_no_bundle(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    monkeypatch: pytest.MonkeyPatch,
    *,
    client: str,
) -> None:
    """A client that hangs up while it waits for the fetch gets no bundle built and no event.

    The wait ends at its next poll, and the route builds no bundle and sends
    no ScopePolicyUnavailable event, which counts the clients that were not
    served. The same for a
    client with no policy (no base_hash), which waits for the fetch too.

    Mutation: going on past the wait for a client that left counts it in
    ScopePolicyUnavailable, as a client this server could not serve.
    """
    bed, origin, _ = await _bed(tmp_path, git_http, make_origin)
    new = origin.commit("master")
    built: list[str | None] = []
    events: list[str] = []
    make_bundle = GitPolicyFetcher.make_bundle

    def recorded(
        self: GitPolicyFetcher, base_hash: str | None = None, *, head: str | None = None
    ) -> PolicyBundle:
        built.append(base_hash)
        return make_bundle(self, base_hash, head=head)

    async def hung_up(_self: Request) -> bool:
        return True

    def event(_title: str, message: str, tags: dict[str, str] | None = None) -> None:
        del tags  # only the message is asserted on
        events.append(message)

    monkeypatch.setattr(GitPolicyFetcher, "make_bundle", recorded)
    monkeypatch.setattr(Request, "is_disconnected", hung_up)
    monkeypatch.setattr(metrics, "event", event)

    r, held = await _get_held(bed, **({"base_hash": new} if client == "ahead" else {}))

    assert held == pytest.approx(scopes_api._FRESH_FETCH_POLL_SECONDS)
    _assert_told_to_retry(r)
    assert _published(bed) == [_SYNC]
    assert _outcomes(emitted) == ["disconnected"]
    assert built == []
    assert events == []
    assert bed.leader.refused == []


@pytest.mark.asyncio
async def test_a_client_told_to_retry_after_an_older_fetch_is_served_by_the_next_claim(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
) -> None:
    """A client ahead of the clone gets a 503 for no longer than the wait.

    A client ahead of the clone that rode a claim whose fetch started
    before its commit was pushed is told to retry. Once that claim is older
    than the wait, the next request asks for a fetch of its own, which
    brings the commit: the 503 lasts no longer than the wait.

    Mutation: a claim that never ages tells such a client to retry for good.
    """
    bed, origin, old = await _bed(tmp_path, git_http, make_origin)
    bed.leader.on_publish = bed.sync_after(0.0)
    assert (await _get(bed)).json()["hash"] == old
    new = origin.commit("master")
    _assert_told_to_retry(await _get(bed, base_hash=new))
    _age_claims(opal_server_config.SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS)

    r = await _get(bed, base_hash=new)

    _assert_empty_diff_at(r, new)
    assert _published(bed) == [_SYNC, _SYNC]
    assert _outcomes(emitted) == ["fetched"] * 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("client", "wording"),
    [
        ("ahead", "a client ahead of this server's clone"),
        ("no_policy", "a client with no policy"),
    ],
)
@pytest.mark.usefixtures("emitted")
async def test_the_wait_s_log_line_names_which_kind_of_client_waited(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    records: list[Record],
    *,
    client: str,
    wording: str,
) -> None:
    bed, origin, _ = await _bed(tmp_path, git_http, make_origin)
    new = origin.commit("master")
    bed.leader.on_publish = bed.sync_after(0.0)

    r = await _get(bed, **({"base_hash": new} if client == "ahead" else {}))

    assert r.status_code == 200, r.text
    waited = [
        record["message"]
        for record in records
        if "this server's fetch of the scope's branch" in record["message"]
    ]
    assert len(waited) == 1, waited
    assert re.fullmatch(
        rf"Scope live: {re.escape(wording)} waited \d+\.\ds for this server's "
        r"fetch of the scope's branch \(fetched\)",
        waited[0],
    ), waited


@pytest.mark.asyncio
@pytest.mark.usefixtures("emitted")
async def test_a_503_to_a_client_ahead_of_the_clone_is_logged_and_sent_as_an_event(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    records: list[Record],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each such 503 is an INFO line and a ScopePolicyUnavailable event of its own.

    The INFO line says how the wait ended, and the event is apart from the
    one for a clone in progress.
    """
    _shed_at_the_cap(monkeypatch)
    bed, origin, _ = await _bed(tmp_path, git_http, make_origin)
    new = origin.commit("master")
    events: list[tuple[str, str, dict[str, str] | None]] = []
    monkeypatch.setattr(
        metrics,
        "event",
        lambda title, message, tags=None: events.append((title, message, tags)),
    )

    r = await _get(bed, base_hash=new)

    _assert_told_to_retry(r)
    assert events == [
        (
            "ScopePolicyUnavailable",
            "Scope live policy 503 (clone behind the client)",
            {"scope_id": "live", "status": "503", "retryable": "true"},
        )
    ]
    assert [
        (record["level"].name, record["message"])
        for record in records
        if "returning 503" in record["message"]
    ] == [
        (
            "INFO",
            (
                "Scope live: the client holds a commit this server's clone has not "
                "reached, and no fetch of the branch that started since a request "
                "held it succeeded (shed): returning 503"
            ),
        )
    ]


# --- a client ahead of a clone that is being made -----------------------------


class _CloneUnderWay:
    """The bed's clone as a git command-line clone leaves it just before it is put in place.

    It is in the directory beside the clone's path, with the clone's lock held.
    """

    def __init__(self, bed: _Bed) -> None:
        self.path = bed.clone
        self.beside = bed.clone.parent / f".{bed.clone.name}.clone-{'0' * 16}"
        self.path.rename(self.beside)
        lock = take_clone_lock(self.path)
        assert lock is not None
        self._lock = lock

    async def put_in_place_once_waited_for(self, *, started_now: bool) -> None:
        """Rename the clone into place once a request is held for it, and release its lock.

        That is as git_cli does. With ``started_now``, the clone's ALL mark is
        dated then, as for a clone that started after the request.
        """
        await until(lambda: scopes_api._clone_wait_inflight == 1)
        if started_now:
            git_fetcher._write_fetch_marks(
                self.beside / ".git" / "opal-fetched",
                [git_fetcher._FETCH_MARK_ALL],
                time.time(),
            )
        self.beside.rename(self.path)
        drop_clone_lock(self._lock)


@pytest.mark.asyncio
@pytest.mark.usefixtures("emitted")
async def test_a_client_ahead_of_a_clone_being_made_is_not_served_its_older_head(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client ahead of a clone that started before its request is told to retry.

    The clone, at H1, is still beside its path when the request comes, so
    nothing can tell yet that the client is ahead of it; H2, a child of H1,
    is pushed meanwhile, and the client holds it. Once the clone is in place
    the client is told to retry: the clone started before the request.

    Mutation: serving what the clone holds once it is in place sends the
    client back to H1.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 40.0)
    bed, origin, _ = await _bed(tmp_path, git_http, make_origin)
    under_way = _CloneUnderWay(bed)
    new = origin.commit("master")
    landing = asyncio.ensure_future(under_way.put_in_place_once_waited_for(started_now=False))

    r = await _get(bed, base_hash=new)
    await landing

    if r.status_code == 200:
        assert r.json()["hash"] not in _history(origin, new), "an older bundle"
    _assert_told_to_retry(r)


@pytest.mark.asyncio
@pytest.mark.usefixtures("emitted")
async def test_a_clone_that_started_after_the_request_shows_a_commit_gone(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A clone that started after the request and lacks the client's commit serves the full bundle.

    A clone that started after the request and does not have the client's
    commit shows that the branch does not hold it: the full bundle of its
    head, once it is in place.

    Mutation: telling every client the clone has not reached to retry
    refuses such a client every policy until it is past the wait.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 40.0)
    bed, _, head = await _bed(tmp_path, git_http, make_origin)
    under_way = _CloneUnderWay(bed)
    landing = asyncio.ensure_future(under_way.put_in_place_once_waited_for(started_now=True))

    r = await _get(bed, base_hash="f" * 40)
    await landing

    _assert_full_at(r, head)
