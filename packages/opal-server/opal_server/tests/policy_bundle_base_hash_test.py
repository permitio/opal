"""Which ``base_hash`` the policy bundle of ``GET /policy`` is diffed from.

``GET /policy?base_hash=`` returns the changes since the commit the client
already has. The policy repo's clone holds every branch of the repository,
not only the one the repo watcher tracks (``POLICY_REPO_MAIN_BRANCH``), so a
commit is diffed from only when ``base_hash`` is its full 40-character hash
and it is in the history of the tracked branch's head. Any other
``base_hash`` (a short hash, a branch or tag name, a revision expression, a
tag object, another branch's commit, a commit not in the clone that a fetch
since a client sent it did not bring) gets the full bundle, which names
nothing of other branches.

opal-client sends the ``hash`` of the last bundle it loaded: the full hash of
the tracked branch's head then, so it keeps getting diff bundles.

A client may hold a newer commit than the replica it asks: one that another
replica, whose clone was fetched later, served it. The route never answers
such a client with an older bundle: while no fetch of the clone is dated
after the first request that sent the commit, it answers 503 with
Retry-After and asks for a pull (see "a base_hash this replica's clone has
not reached" below).
"""

import asyncio
import os
import shutil
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, List, Optional, Set

import opal_server.policy.bundles.api as bundles_api
import pygit2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from git import Repo
from httpx import Response
from opal_common.git_utils.branch_tracker import FETCH_RECORD_NAME, BranchTracker
from opal_common.git_utils.repo_cloner import RepoClonePathFinder, RepoCloner
from opal_common.tests.redaction_fixtures import capture_logs
from opal_server.config import PolicySourceTypes, opal_server_config
from opal_server.policy.bundles.api import PolicyPullAsker, router
from opal_server.server import OpalServer
from opal_server.tests.token_route_master_token_test import _signer
from tenacity import stop_after_attempt

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

OTHER_FILE = "other_branch_plan.rego"


@dataclass
class Clone:
    """The tracked branch (master) has ``root``, ``first`` and ``head``; the
    branch ``other`` grew from ``root`` and has ``other_first`` and
    ``other_head``, with ``other.rego`` and OTHER_FILE, which master does not
    have."""

    client: TestClient
    root: str
    first: str
    head: str
    other_first: str
    other_head: str
    other_tree: str
    other_blob: str
    tag_on_other: str
    tag_on_first: str


@pytest.fixture(autouse=True)
def _clone_path(monkeypatch, tmp_path):
    monkeypatch.setattr(
        opal_server_config, "POLICY_REPO_CLONE_PATH", str(tmp_path / "regoclone")
    )
    monkeypatch.setattr(
        opal_server_config, "POLICY_REPO_CLONE_FOLDER_PREFIX", "opal_repo_clone"
    )
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_REUSE_CLONE_PATH", True)
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_MAIN_BRANCH", "master")
    monkeypatch.setattr(bundles_api, "_first_held_at", OrderedDict())


async def _clone_as_the_watcher_does(origin, base_clone_path: Path) -> str:
    """Clone ``origin``'s tracked branch under ``base_clone_path`` and check it
    out, as the repo watcher does; the clone's path."""
    path = RepoClonePathFinder(
        base_clone_path=str(base_clone_path),
        clone_subdirectory_prefix=opal_server_config.POLICY_REPO_CLONE_FOLDER_PREFIX,
        use_fixed_path=opal_server_config.POLICY_REPO_REUSE_CLONE_PATH,
    ).create_new_clone_path()
    cloner = RepoCloner(
        origin.url,
        path,
        branch_name=opal_server_config.POLICY_REPO_MAIN_BRANCH,
        retry_config={"stop": stop_after_attempt(1), "reraise": True},
    )
    cloned = (await cloner.clone()).repo
    BranchTracker(cloned, branch_name=opal_server_config.POLICY_REPO_MAIN_BRANCH)
    cloned.close()
    return path


async def _clone(make_origin, tmp_path) -> Clone:
    """The policy repo, cloned and checked out as the repo watcher does it, and
    a client of the bundle route.

    The origin also has the branches ``dev`` and ``feature/x`` (see
    make_origin). The clone gets two annotated tags, one on ``other_head``
    and one on ``first``, and a local branch ``other``.
    """
    origin = make_origin(tmp_path / "origin.git")
    root = str(origin.repo.references["refs/heads/master"].target)
    origin.branch("other")
    first = origin.commit("master", {"first.rego": "package first\n"})
    head = origin.commit("master", {"head.rego": "package head\n"})
    other_first = origin.commit("other", {"other.rego": "package other\n"})
    other_head = origin.commit("other", {OTHER_FILE: "package plan\n"})

    path = await _clone_as_the_watcher_does(
        origin, Path(opal_server_config.POLICY_REPO_CLONE_PATH)
    )

    repo = pygit2.Repository(path)
    signature = pygit2.Signature("opal-test", "opal-test@example.com")
    commit_type = pygit2.enums.ObjectType.COMMIT
    tag_on_other = repo.create_tag("on-other", other_head, commit_type, signature, "")
    tag_on_first = repo.create_tag("on-first", first, commit_type, signature, "")
    other_commit = repo[other_head]
    assert isinstance(other_commit, pygit2.Commit)
    repo.branches.local.create("other", other_commit)
    other_tree = other_commit.tree
    other_blob = other_tree[OTHER_FILE].id
    repo.free()

    app = FastAPI()
    app.include_router(router)
    return Clone(
        client=TestClient(app, raise_server_exceptions=False),
        root=root,
        first=first,
        head=head,
        other_first=other_first,
        other_head=other_head,
        other_tree=str(other_tree.id),
        other_blob=str(other_blob),
        tag_on_other=str(tag_on_other),
        tag_on_first=str(tag_on_first),
    )


def _policy(clone: Clone, base_hash: str) -> Response:
    return clone.client.get("/policy", params={"base_hash": base_hash})


def _assert_full(response: Response, clone: Clone):
    assert response.status_code == 200, response.text
    bundle = response.json()
    assert bundle["hash"] == clone.head
    assert bundle["old_hash"] is None
    assert bundle["deleted_files"] is None
    named = (clone.other_first, clone.other_head, "other.rego", OTHER_FILE)
    for text in (*named, "dev.rego"):
        assert text not in response.text


# The values a client could send that name something other than a commit of
# the tracked branch's history by its full hash. The full hash of a commit the
# clone does not have is not one: see "a base_hash this replica's clone has not
# reached" below.
_FULL_BUNDLE_FORMS: list[tuple[str, Callable[[Clone], str]]] = [
    ("other head, full hash", lambda c: c.other_head),
    ("other head, 7 hex", lambda c: c.other_head[:7]),
    ("other head, 4 hex", lambda c: c.other_head[:4]),
    ("other head, 39 hex", lambda c: c.other_head[:39]),
    ("other head, upper case", lambda c: c.other_head.upper()),
    ("other head + newline", lambda c: c.other_head + "\n"),
    ("space + other head", lambda c: " " + c.other_head),
    ("other head~1", lambda c: c.other_head + "~1"),
    ("other head^", lambda c: c.other_head + "^"),
    ("other head^{commit}", lambda c: c.other_head + "^{commit}"),
    ("other first commit, full hash", lambda c: c.other_first),
    ("other head's tree, full hash", lambda c: c.other_tree),
    ("other head's file, full hash", lambda c: c.other_blob),
    ("tag object on other head", lambda c: c.tag_on_other),
    ("tag name on-other", lambda c: "on-other"),
    ("origin/other", lambda c: "origin/other"),
    ("refs/remotes/origin/other", lambda c: "refs/remotes/origin/other"),
    ("local branch other", lambda c: "other"),
    ("refs/heads/other", lambda c: "refs/heads/other"),
    ("FETCH_HEAD", lambda c: "FETCH_HEAD"),
    ("HEAD", lambda c: "HEAD"),
    ("@", lambda c: "@"),
    (":/<text>", lambda c: ":/commit on other"),
    ("no such ref", lambda c: "origin/nope"),
    ("own first commit, 7 hex", lambda c: c.first[:7]),
    ("own head~1", lambda c: c.head + "~1"),
    ("tag object on own first commit", lambda c: c.tag_on_first),
    ("tag name on-first", lambda c: "on-first"),
    ("option --all", lambda c: "--all"),
    ("option -n", lambda c: "-n"),
    ("empty", lambda c: ""),
    ("10000 characters", lambda c: "x" * 10_000),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "base_hash",
    [form for _, form in _FULL_BUNDLE_FORMS],
    ids=[label for label, _ in _FULL_BUNDLE_FORMS],
)
async def test_a_base_hash_that_is_not_the_full_hash_of_a_tracked_commit_gets_the_full_bundle(
    make_origin, tmp_path, base_hash
):
    clone = await _clone(make_origin, tmp_path)

    _assert_full(_policy(clone, base_hash(clone)), clone)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "base_hash",
    [lambda c: c.first, lambda c: c.root],
    ids=["own first commit", "root commit every branch shares"],
)
async def test_a_full_hash_from_the_tracked_branchs_history_gets_a_diff(
    make_origin, tmp_path, base_hash
):
    clone = await _clone(make_origin, tmp_path)
    base = base_hash(clone)

    response = _policy(clone, base)

    assert response.status_code == 200, response.text
    bundle = response.json()
    assert (bundle["old_hash"], bundle["hash"]) == (base, clone.head)
    assert OTHER_FILE not in response.text and "other.rego" not in response.text


@pytest.mark.asyncio
async def test_the_tracked_branchs_head_gets_an_empty_diff(make_origin, tmp_path):
    clone = await _clone(make_origin, tmp_path)

    response = _policy(clone, clone.head)

    assert response.status_code == 200, response.text
    bundle = response.json()
    assert (bundle["old_hash"], bundle["hash"]) == (clone.head, clone.head)
    assert bundle["policy_modules"] == [] and bundle["data_modules"] == []


@pytest.mark.asyncio
async def test_no_base_hash_gets_the_full_bundle(make_origin, tmp_path):
    clone = await _clone(make_origin, tmp_path)

    _assert_full(clone.client.get("/policy"), clone)


# --- a base_hash this replica's clone has not reached -------------------------
#
# Every replica of a server has its own clone of the policy repo, fetched on
# its own schedule. A client that got its policy from a replica whose clone
# was fetched later holds a commit an older clone does not have, and may ask
# the older replica next (a reconnect, a load balancer).


class _Watchers:
    """The repo watchers GET /policy asks to pull. In the server, its
    PolicyPullAsker publishes POLICY_REPO_WEBHOOK_TOPIC, as a push webhook
    does; here the ask is counted. With ``down`` it fails, as it does with
    the broadcaster down; with ``stuck`` it never ends."""

    def __init__(self) -> None:
        self.asked = 0
        self.down = False
        self.stuck = False
        self.asker = PolicyPullAsker(self._publish)

    async def _publish(self) -> None:
        self.asked += 1
        if self.stuck:
            await asyncio.Event().wait()
        if self.down:
            raise ConnectionError("the broadcaster is down")


@dataclass
class _Replica:
    """A replica whose clone of ``origin`` last fetched an hour ago, at ``h1``;
    the origin's tracked branch has since moved to ``h2``, a child of ``h1``.
    ``path`` is the replica's POLICY_REPO_CLONE_PATH, ``clone`` the clone's
    own path."""

    origin: Any
    path: Path
    clone: str
    h1: str
    h2: str


async def _behind(make_origin, tmp_path) -> _Replica:
    origin = make_origin(tmp_path / "origin.git")
    h1 = str(origin.repo.references["refs/heads/master"].target)
    path = tmp_path / "replica-1"
    clone = await _clone_as_the_watcher_does(origin, path)
    _fetched_an_hour_ago(path)
    h2 = origin.commit("master", {"h2.rego": "package h2\n"})
    return _Replica(origin=origin, path=path, clone=clone, h1=h1, h2=h2)


def _history(origin, commit: str) -> Set[str]:
    """The commits in the history of ``commit`` in the origin, without it."""
    return {str(c.id) for c in origin.repo.walk(pygit2.Oid(hex=commit))} - {commit}


def _fetched_an_hour_ago(replica: Path) -> None:
    """Date everything under the replica's clone path an hour back: the clone,
    and what its tracker keeps of its last fetch."""
    dated = time.time() - 3600
    for path in [replica, *replica.rglob("*")]:
        os.utime(path, (dated, dated), follow_symlinks=False)


def _ask(
    replica: Path, monkeypatch, watchers: Optional[_Watchers] = None, **params
) -> Response:
    """GET /policy of the replica whose clone is under ``replica``, which asks
    ``watchers`` for a pull (none: the app has no way to ask)."""
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_CLONE_PATH", str(replica))
    app = FastAPI()
    app.include_router(router)
    if watchers is not None:
        app.state.policy_pull = watchers.asker
    client = TestClient(app, raise_server_exceptions=False)
    return client.get("/policy", params=params)


def _pull(clone: str) -> None:
    """The pull the leader's repo watcher makes when it is asked."""
    repo = Repo(clone)
    try:
        BranchTracker(
            repo, branch_name=opal_server_config.POLICY_REPO_MAIN_BRANCH
        ).pull()
    finally:
        repo.close()


def _full_bundle_of(response: Response, head: str) -> None:
    assert response.status_code == 200, response.text
    bundle = response.json()
    assert (bundle["old_hash"], bundle["hash"]) == (None, head)


@pytest.mark.asyncio
async def test_a_base_hash_a_later_fetched_replica_served_never_gets_an_older_bundle(
    make_origin, tmp_path, monkeypatch
):
    """Two replicas, each with its own clone of one origin: the first last
    fetched an hour ago, at H1; the second cloned after the origin moved to
    H2, a child of H1. A client the second served holds H2 and asks the
    first: it keeps H2, is told to retry, and the first replica asks the
    repo watchers to pull.

    Mutation: building the bundle from the first clone as it is serves the
    full bundle of H1, and the client goes back to it.
    """
    older = await _behind(make_origin, tmp_path)
    newer = tmp_path / "replica-2"
    await _clone_as_the_watcher_does(older.origin, newer)
    held = _ask(newer, monkeypatch).json()["hash"]
    assert held == older.h2
    watchers = _Watchers()

    r = _ask(older.path, monkeypatch, watchers, base_hash=held)

    if r.status_code == 200:
        assert r.json()["hash"] not in _history(older.origin, held), "an older bundle"
    assert r.status_code == 503, r.text
    assert int(r.headers["Retry-After"]) > 0
    assert watchers.asked == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fetched", ["cloned", "pulled"])
async def test_a_fetch_that_ended_before_the_client_asked_does_not_show_its_commit_gone(
    make_origin, tmp_path, monkeypatch, fetched
):
    """The replica cloned, or pulled, moments ago, at H1; the origin has
    moved to H2 since, and a replica fetched later served H2 to a client,
    which asks this one next (after this replica's own notification of H1,
    say). That fetch ended before any request with H2: it does not show
    that the branch does not hold H2, and the client keeps it.

    Mutation: taking any fetch that ended within the last 10 seconds for
    one that shows it serves the full bundle of H1.
    """
    origin = make_origin(tmp_path / "origin.git")
    path = tmp_path / "replica-1"
    clone = await _clone_as_the_watcher_does(origin, path)
    if fetched == "pulled":
        _fetched_an_hour_ago(path)
        origin.commit("master", {"h1.rego": "package h1\n"})
        _pull(clone)
    h2 = origin.commit("master", {"h2.rego": "package h2\n"})
    watchers = _Watchers()

    r = _ask(path, monkeypatch, watchers, base_hash=h2)

    if r.status_code == 200:
        assert r.json()["hash"] not in _history(origin, h2), "an older bundle"
    assert r.status_code == 503, r.text
    assert watchers.asked == 1


@pytest.mark.asyncio
async def test_after_the_pull_the_same_request_gets_the_empty_diff(
    make_origin, tmp_path, monkeypatch
):
    replica = await _behind(make_origin, tmp_path)
    watchers = _Watchers()
    first = _ask(replica.path, monkeypatch, watchers, base_hash=replica.h2)
    assert first.status_code == 503, first.text

    _pull(replica.clone)
    r = _ask(replica.path, monkeypatch, watchers, base_hash=replica.h2)

    assert r.status_code == 200, r.text
    bundle = r.json()
    assert (bundle["old_hash"], bundle["hash"]) == (replica.h2, replica.h2)
    assert bundle["policy_modules"] == [] and bundle["data_modules"] == []
    assert watchers.asked == 1


@pytest.mark.asyncio
async def test_a_base_hash_in_no_history_gets_the_full_bundle_after_the_pull_it_asked(
    make_origin, tmp_path, monkeypatch
):
    """A commit the origin does not hold (a force push took it off the
    branch, or it is another repository's) cannot be told from a newer one
    until the replica has fetched since a client sent it: then it gets the
    full bundle of the replica's head, as before.

    Mutation: a fetch record the pull does not date keeps the client at 503.
    """
    replica = await _behind(make_origin, tmp_path)
    elsewhere = make_origin(tmp_path / "elsewhere.git")
    unknown = elsewhere.commit("master", {"elsewhere.rego": "package elsewhere\n"})
    assert unknown not in _history(replica.origin, replica.h2) | {replica.h2}
    watchers = _Watchers()
    first = _ask(replica.path, monkeypatch, watchers, base_hash=unknown)
    assert first.status_code == 503, first.text

    _pull(replica.clone)

    _full_bundle_of(
        _ask(replica.path, monkeypatch, watchers, base_hash=unknown), replica.h2
    )
    assert watchers.asked == 1


def _unknown(make_origin, tmp_path, name: str) -> str:
    """A commit of another repository: one no fetch of the replica brings."""
    elsewhere = make_origin(tmp_path / f"{name}.git")
    return elsewhere.commit("master", {f"{name}.rego": f"package {name}\n"})


@pytest.mark.asyncio
async def test_a_request_that_first_sent_a_commit_counts_for_no_longer_than_a_minute(
    make_origin, tmp_path, monkeypatch
):
    """A commit a force push took off the branch can be pushed again: a
    request that sent it more than 60 seconds before no longer dates when a
    client held it, and a pull since shows nothing.

    Mutation: counting the first request for good serves the full bundle.
    """
    replica = await _behind(make_origin, tmp_path)
    unknown = _unknown(make_origin, tmp_path, "elsewhere")
    watchers = _Watchers()
    first = _ask(replica.path, monkeypatch, watchers, base_hash=unknown)
    assert first.status_code == 503, first.text
    _pull(replica.clone)
    bundles_api._first_held_at[unknown] -= bundles_api._FIRST_HELD_SECONDS

    r = _ask(replica.path, monkeypatch, watchers, base_hash=unknown)

    assert r.status_code == 503, r.text


@pytest.mark.asyncio
async def test_a_worker_keeps_the_first_requests_of_so_many_commits(
    make_origin, tmp_path, monkeypatch
):
    """The oldest goes first: a request with it afterwards counts as the
    first one, and a pull before it shows nothing.

    Mutation: keeping every commit lets the first one's pull serve the
    full bundle.
    """
    monkeypatch.setattr(bundles_api, "_FIRST_HELD_MAX", 1)
    replica = await _behind(make_origin, tmp_path)
    older = _unknown(make_origin, tmp_path, "older")
    newer = _unknown(make_origin, tmp_path, "newer")
    watchers = _Watchers()
    for unknown in (older, newer):
        r = _ask(replica.path, monkeypatch, watchers, base_hash=unknown)
        assert r.status_code == 503, r.text
    _pull(replica.clone)

    _full_bundle_of(
        _ask(replica.path, monkeypatch, watchers, base_hash=newer), replica.h2
    )
    r = _ask(replica.path, monkeypatch, watchers, base_hash=older)
    assert r.status_code == 503, r.text


@pytest.mark.asyncio
async def test_a_commit_the_clone_has_past_its_head_is_not_answered_with_the_head(
    make_origin, tmp_path, monkeypatch
):
    """The clone holds every branch: a commit of another branch that the
    tracked branch has since moved to is in the clone, and its history holds
    the clone's head. A client that holds it holds a newer commit.

    Mutation: looking only for commits the clone lacks serves the full
    bundle of the older head.
    """
    origin = make_origin(tmp_path / "origin.git")
    origin.branch("next")
    h2 = origin.commit("next", {"h2.rego": "package h2\n"})
    path = tmp_path / "replica-1"
    await _clone_as_the_watcher_does(origin, path)
    _fetched_an_hour_ago(path)
    origin.repo.references["refs/heads/master"].set_target(pygit2.Oid(hex=h2))
    watchers = _Watchers()

    r = _ask(path, monkeypatch, watchers, base_hash=h2)

    assert r.status_code == 503, r.text
    assert watchers.asked == 1


def _on_an_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


@pytest.mark.asyncio
async def test_the_check_for_a_commit_the_clone_has_not_reached_runs_off_the_loop(
    make_origin, tmp_path, monkeypatch
):
    """The check starts git processes (cat-file, merge-base) and reads the
    fetch record: on the event loop, every other request of the worker
    would wait for them.

    Mutation: calling them from the route runs them on the event loop.
    """
    replica = await _behind(make_origin, tmp_path)
    on_the_loop: List[bool] = []
    for name in ("base_hash_not_reached", "last_fetch_time"):

        def spy(*args, _real=getattr(bundles_api, name), **kwargs):
            on_the_loop.append(_on_an_event_loop())
            return _real(*args, **kwargs)

        monkeypatch.setattr(bundles_api, name, spy)

    r = _ask(replica.path, monkeypatch, _Watchers(), base_hash=replica.h2)

    assert r.status_code == 503, r.text
    assert on_the_loop == [False, False]


@pytest.mark.asyncio
async def test_an_api_bundle_source_is_answered_as_before(
    make_origin, tmp_path, monkeypatch
):
    """Each replica makes the commits of an API bundle source itself, so they
    differ on every replica by design: a base_hash from another replica gets
    the full bundle of this one's head, whatever the clone's fetch record
    says, and no pull is asked."""
    replica = await _behind(make_origin, tmp_path)
    monkeypatch.setattr(opal_server_config, "POLICY_SOURCE_TYPE", PolicySourceTypes.Api)
    watchers = _Watchers()

    r = _ask(replica.path, monkeypatch, watchers, base_hash=replica.h2)

    _full_bundle_of(r, replica.h1)
    assert watchers.asked == 0


@pytest.mark.asyncio
async def test_no_base_hash_is_answered_as_before(make_origin, tmp_path, monkeypatch):
    replica = await _behind(make_origin, tmp_path)
    watchers = _Watchers()

    _full_bundle_of(_ask(replica.path, monkeypatch, watchers), replica.h1)
    assert watchers.asked == 0


@pytest.mark.asyncio
async def test_a_clone_with_no_fetch_record_is_answered_as_before(
    make_origin, tmp_path, monkeypatch
):
    """A clone with no fetch record (one an earlier release made, or one no
    repo watcher of this server keeps) cannot tell how old it is: a
    base_hash it has not reached gets the full bundle, as before, and no
    pull is asked. The record comes with the clone's next pull."""
    replica = await _behind(make_origin, tmp_path)
    (Path(replica.clone) / ".git" / FETCH_RECORD_NAME).unlink()
    watchers = _Watchers()

    r = _ask(replica.path, monkeypatch, watchers, base_hash=replica.h2)

    _full_bundle_of(r, replica.h1)
    assert watchers.asked == 0


@pytest.mark.asyncio
async def test_a_fetch_record_dated_after_now_is_no_recent_fetch(
    make_origin, tmp_path, monkeypatch
):
    """A record dated ahead of the clock (the clock was set back since it was
    written) shows no fetch the replica can date: it asks for a pull, which
    dates the record anew."""
    replica = await _behind(make_origin, tmp_path)
    ahead = time.time() + 3600
    os.utime(Path(replica.clone) / ".git" / FETCH_RECORD_NAME, (ahead, ahead))
    watchers = _Watchers()

    r = _ask(replica.path, monkeypatch, watchers, base_hash=replica.h2)

    assert r.status_code == 503, r.text
    assert watchers.asked == 1


@pytest.mark.asyncio
async def test_a_worker_asks_for_one_pull_per_retry_after(
    make_origin, tmp_path, monkeypatch
):
    """The requests that come while the pull asked for is on its way ask for
    no other, and get the 503 all the same; once a client told to retry has
    had the time to, the next request asks again."""
    replica = await _behind(make_origin, tmp_path)
    watchers = _Watchers()

    for _ in range(3):
        r = _ask(replica.path, monkeypatch, watchers, base_hash=replica.h2)
        assert r.status_code == 503, r.text
    assert watchers.asked == 1

    monkeypatch.setattr(bundles_api, "_RETRY_AFTER_SECONDS", 0)
    assert (
        _ask(replica.path, monkeypatch, watchers, base_hash=replica.h2).status_code
        == 503
    )
    assert watchers.asked == 2


@pytest.mark.asyncio
async def test_an_ask_that_fails_is_logged_and_the_next_request_asks_again(
    make_origin, tmp_path, monkeypatch
):
    replica = await _behind(make_origin, tmp_path)
    watchers = _Watchers()
    watchers.down = True

    with capture_logs() as logs:
        r = _ask(replica.path, monkeypatch, watchers, base_hash=replica.h2)

    assert r.status_code == 503, r.text
    (line,) = [line for line in logs.text if "Could not ask" in line]
    assert "WARNING" in line and "the broadcaster is down" in line
    watchers.down = False
    assert (
        _ask(replica.path, monkeypatch, watchers, base_hash=replica.h2).status_code
        == 503
    )
    assert watchers.asked == 2


@pytest.mark.asyncio
async def test_an_ask_that_does_not_end_holds_the_request_no_longer_than_retry_after(
    make_origin, tmp_path, monkeypatch
):
    """A broadcaster that holds the ask does not hold the request: it gets the
    503 once its Retry-After has passed.

    Mutation: awaiting the ask itself holds the request until the test's
    timeout.
    """
    replica = await _behind(make_origin, tmp_path)
    monkeypatch.setattr(bundles_api, "_RETRY_AFTER_SECONDS", 0.1)
    watchers = _Watchers()
    watchers.stuck = True

    r = _ask(replica.path, monkeypatch, watchers, base_hash=replica.h2)

    assert r.status_code == 503, r.text
    assert watchers.asked == 1


@pytest.mark.asyncio
async def test_an_app_that_cannot_ask_for_a_pull_still_keeps_the_clients_policy(
    make_origin, tmp_path, monkeypatch
):
    replica = await _behind(make_origin, tmp_path)

    r = _ask(replica.path, monkeypatch, base_hash=replica.h2)

    assert r.status_code == 503, r.text


@pytest.mark.asyncio
async def test_the_server_asks_its_repo_watchers_on_the_webhook_topic(
    make_origin, tmp_path, monkeypatch
):
    """The server's GET /policy asks for the pull on POLICY_REPO_WEBHOOK_TOPIC,
    where the leader's repo watcher listens for push webhooks (and, through
    the broadcaster, every server's)."""
    replica = await _behind(make_origin, tmp_path)
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_CLONE_PATH", str(replica.path))
    monkeypatch.setattr("opal_server.server.configure_logs", lambda: None)
    server = OpalServer(
        init_policy_watcher=False,
        init_publisher=False,
        broadcaster_uri=None,
        enable_jwks_endpoint=False,
        signer=_signer(with_keys=False),
        master_token="master",
    )
    topic = opal_server_config.POLICY_REPO_WEBHOOK_TOPIC
    heard: List[str] = []

    async def on_webhook(subscription, data) -> None:
        heard.append(subscription.topic)

    await server.pubsub.endpoint.subscribe([topic], on_webhook)
    client = TestClient(server.app, raise_server_exceptions=False)

    r = client.get("/policy", params={"base_hash": replica.h2})

    assert r.status_code == 503, r.text
    assert heard == [topic]
