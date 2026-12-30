"""GET /scopes/{scope_id}/policy builds a bundle once for all the requests that want it at once.

Requests for the same bundle at the same time share one build: the same
clone, the same head of the same branch in it, the same commit to diff from
(none for the full bundle, whatever base_hash got it) and the same source
settings (GitPolicyFetcher.bundle_key), whichever scope they are for. Requests
for different bundles get each its own, a worker builds a few at a time, and a
build that fails fails every request that waited for it, each with its own
answer, and no later one. A request that hangs up does not stop the build for
the others. A build serves the head its requests read, even when a fetch moves
the branch while it waits.
"""

import asyncio
import threading
import time
from collections.abc import Awaitable, Callable, Hashable, Iterator
from pathlib import Path
from typing import cast, override

import httpx
import pygit2
import pytest
from fastapi import FastAPI
from fastapi_websocket_pubsub import PubSubEndpoint
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.schemas.policy import PolicyBundle
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import capture_records
from opal_common.tests.loop_clock import loop_turns
from opal_server import git_fetcher
from opal_server.config import opal_server_config
from opal_server.git_cli import write_clone_id_marker
from opal_server.git_fetcher import BranchHeadNotFoundError, GitPolicyFetcher
from opal_server.scopes import api as scopes_api
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.scope_repository import ScopeRepository
from opal_server.scopes.service import ScopesService
from opal_server.shared_builds import SharedBuilds
from opal_server.tests.git_clone import git_clone
from opal_server.tests.scope_fakes import DisabledAuthenticator, NullPubSub, ScopeStore
from opal_server.tests.scope_policy_clone_wait_test import until

_SIG = pygit2.Signature("opal-test", "opal-test@example.com")
# Reached only when the code under test is wrong.
_GIVE_UP_SECONDS = 30


def _tree(origin: pygit2.Repository, root_rego: bytes) -> pygit2.Oid:
    blob = pygit2.enums.FileMode.BLOB
    team = origin.TreeBuilder()
    team.insert("team.rego", origin.create_blob(b"package team\n"), blob)
    root = origin.TreeBuilder()
    root.insert("root.rego", origin.create_blob(root_rego), blob)
    root.insert("team", team.write(), pygit2.enums.FileMode.TREE)
    tree = root.write()
    assert isinstance(tree, pygit2.Oid)
    return tree


def _scope(
    scope_id: str, url: str, branch: str = "main", directories: list[str] | None = None
) -> Scope:
    return Scope(
        scope_id=scope_id,
        policy=GitPolicyScopeSource(
            source_type="git",
            url=url,
            branch=branch,
            auth=NoAuthData(auth_type="none"),
            directories=directories or ["."],
        ),
        data={"entries": []},
    )


class _Bed:
    """An origin with ``main`` and ``dev``, and the server's clone of it under ``base_dir``.

    Both branches have ``root.rego`` and ``team/team.rego``; ``root.rego`` says
    which branch it is on.
    """

    def __init__(self, base_dir: Path) -> None:
        self.base_dir = base_dir
        self.url = str(base_dir / "origin")
        origin = pygit2.init_repository(self.url, bare=True)
        main = origin.create_commit(
            "refs/heads/main", _SIG, _SIG, "main", _tree(origin, b"package main\n"), []
        )
        dev = origin.create_commit(
            "refs/heads/dev", _SIG, _SIG, "dev", _tree(origin, b"package dev\n"), [main]
        )
        origin.set_head("refs/heads/main")
        origin.free()
        self.main, self.dev = str(main), str(dev)
        self.clone = GitPolicyFetcher.repo_clone_path(base_dir, _scope("any", self.url).policy)
        git_clone(self.url, self.clone)
        write_clone_id_marker(self.clone / ".git", self.clone.name)
        # A fetch from after every request here found the clone as it is, so that none is
        # held for one, whichever commit its client has.
        git_fetcher._write_fetch_marks(
            self.clone / ".git" / git_fetcher._FETCH_MARKS_DIR,
            [git_fetcher._FETCH_MARK_ALL],
            time.time() + 3600,
        )

    def fetcher(self, scope: Scope) -> GitPolicyFetcher:
        assert isinstance(scope.policy, GitPolicyScopeSource)
        return GitPolicyFetcher(self.base_dir, scope.scope_id, scope.policy)

    def move(self, branch: str, to: str) -> None:
        """Point the clone's ``origin/<branch>`` at commit ``to``, as a fetch that moved it does."""
        clone = pygit2.Repository(str(self.clone))
        try:
            clone.references[f"refs/remotes/origin/{branch}"].set_target(pygit2.Oid(hex=to))
        finally:
            clone.free()

    def commit(self, name: bytes, contents: bytes) -> str:
        """Move the clone's ``origin/main`` to a commit on ``main`` that adds one file.

        Args:
            name: Its name, which sorts before the others'. TreeBuilder takes UTF-8 alone.
            contents: Its contents.

        Returns:
            The commit's hash.
        """
        clone = pygit2.Repository(str(self.clone))
        try:
            entry = b"100644 " + name + b"\0" + clone.create_blob(contents).raw
            main_tree = clone[self.main].peel(pygit2.Tree)
            tree = clone.write(pygit2.enums.ObjectType.TREE, entry + main_tree.read_raw())
            made = clone.create_commit(None, _SIG, _SIG, "add", tree, [pygit2.Oid(hex=self.main)])
        finally:
            clone.free()
        self.move("main", str(made))
        return str(made)

    def client(self, *scopes: Scope) -> httpx.AsyncClient:
        """A client of the scopes routes on ``scopes``, with authentication off."""
        store = cast(ScopeRepository, ScopeStore(scopes))
        service = ScopesService(base_dir=self.base_dir, scopes=store, pubsub_endpoint=None)
        app = FastAPI()
        app.include_router(
            init_scope_router(
                store,
                cast(JWTAuthenticator, DisabledAuthenticator()),
                cast(PubSubEndpoint, NullPubSub()),
                service,
            ),
            prefix="/scopes",
        )
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://opal")


@pytest.fixture
def bed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Bed:
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    # The bundle at once: these requests are about its build, not the waits before it.
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 0.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS", 0.0)
    return _Bed(tmp_path)


class _Joined[K: Hashable, T](SharedBuilds[K, T]):
    """SharedBuilds that counts the requests that have joined a build, or started one."""

    def __init__(self, what: str) -> None:
        super().__init__(what)
        self.joined = 0

    @override
    async def run(self, key: K, build: Callable[[], Awaitable[T]]) -> T:
        # SharedBuilds.run joins before it first waits: in this step of the loop.
        self.joined += 1
        return await super().run(key, build)


class _Builds:
    """GitPolicyFetcher.make_bundle, recorded, each held until ``go`` is set.

    Except for the scopes in ``free``: theirs runs at once, and is not recorded.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.scopes: list[str] = []
        self.free: set[str] = set()
        self.running = 0
        self.most = 0
        self.go = threading.Event()
        self.fail_with: Exception | None = None
        self._lock = threading.Lock()
        self._shared: _Joined[Hashable, PolicyBundle] = _Joined("scope policy bundle")
        make_bundle = GitPolicyFetcher.make_bundle

        def held(
            fetcher: GitPolicyFetcher, base_hash: str | None = None, *, head: str | None = None
        ) -> PolicyBundle:
            if fetcher._scope_id in self.free:
                return make_bundle(fetcher, base_hash, head=head)
            with self._lock:
                self.scopes.append(fetcher._scope_id)
                self.running += 1
                self.most = max(self.most, self.running)
            try:
                # held past every wait of a test, so a request it holds up fails that wait
                assert self.go.wait(2 * _GIVE_UP_SECONDS)
                if self.fail_with is not None:
                    raise self.fail_with
                return make_bundle(fetcher, base_hash, head=head)
            finally:
                with self._lock:
                    self.running -= 1

        monkeypatch.setattr(GitPolicyFetcher, "make_bundle", held)
        monkeypatch.setattr(scopes_api, "_bundle_builds", self._shared)

    async def all_waiting(self, count: int) -> None:
        """Wait until ``count`` requests wait for their builds."""
        await until(lambda: self._shared.joined >= count)


@pytest.fixture
def builds(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Builds]:
    """The route's builds, held until the test lets them go, or ends."""
    held = _Builds(monkeypatch)
    yield held
    held.go.set()


def _different_bundles(url: str, count: int) -> list[Scope]:
    """``count`` scopes, each on other directories, so that each has a bundle of its own."""
    return [_scope(f"live-{n}", url, directories=["team", f"other-{n}"]) for n in range(count)]


def _rego(response: httpx.Response) -> dict[str, str]:
    assert response.status_code == 200, response.text
    return {m["path"]: m["rego"] for m in response.json()["policy_modules"]}


@pytest.mark.asyncio
async def test_requests_for_one_bundle_at_once_share_one_build(bed: _Bed, builds: _Builds) -> None:
    """One build for many clients of a scope that ask at once, and the bytes of a build alone.

    Mutation: building for each request builds once per request.
    """
    live = _scope("live", bed.url)
    count = 3 * scopes_api._MAX_BUNDLE_BUILDS
    async with bed.client(live) as client:
        requests = [asyncio.ensure_future(client.get("/scopes/live/policy")) for _ in range(count)]
        await builds.all_waiting(count)
        builds.go.set()
        responses = await asyncio.gather(*requests)
        alone = await client.get("/scopes/live/policy")

    assert builds.scopes == ["live", "live"]
    assert {response.status_code for response in responses} == {200}
    assert {response.content for response in responses} == {alone.content}
    assert _rego(alone) == {"root.rego": "package main\n", "team/team.rego": "package team\n"}


@pytest.mark.asyncio
async def test_requests_whose_base_hash_gets_the_full_bundle_share_its_build(
    bed: _Bed, builds: _Builds
) -> None:
    """One build for every base_hash that cannot be diffed from, and for no base_hash.

    So clients that hold different commits the branch does not have, as after
    a force push, take one of the worker's turns between them.

    Mutation: a key with the base_hash as the client sent it builds the same
    full bundle once for each of them.
    """
    asked = [None, "", "not-a-commit", bed.main[:12], "0" * 40, "f" * 40, bed.dev]
    live = _scope("live", bed.url)
    async with bed.client(live) as client:
        requests = [
            asyncio.ensure_future(
                client.get(
                    "/scopes/live/policy",
                    params={} if base_hash is None else {"base_hash": base_hash},
                )
            )
            for base_hash in asked
        ]
        await builds.all_waiting(len(asked))
        builds.go.set()
        responses = await asyncio.gather(*requests)

    assert builds.scopes == ["live"]
    assert {response.content for response in responses} == {responses[0].content}
    assert responses[0].json()["old_hash"] is None
    assert _rego(responses[0]) == {
        "root.rego": "package main\n",
        "team/team.rego": "package team\n",
    }


@pytest.mark.asyncio
async def test_requests_for_different_bundles_at_once_get_each_its_own(
    bed: _Bed, builds: _Builds
) -> None:
    """Scopes on one clone share a build only for the same branch and settings.

    Another branch, other directories, or another commit to diff from is
    another bundle; two scopes with the same source share one.

    Mutation: leaving the branch's head, the source's settings or the commit
    to diff from out of the key serves one scope another's bundle.
    """
    scopes = [
        _scope("main", bed.url),
        _scope("main-too", bed.url),
        _scope("dev", bed.url, branch="dev"),
        _scope("team", bed.url, directories=["team"]),
    ]
    asked = [
        ("main", None),
        ("main-too", None),
        ("dev", None),
        ("team", None),
        ("dev", bed.main),
    ]
    async with bed.client(*scopes) as client:
        requests = [
            asyncio.ensure_future(
                client.get(
                    f"/scopes/{scope_id}/policy",
                    params={} if base_hash is None else {"base_hash": base_hash},
                )
            )
            for scope_id, base_hash in asked
        ]
        await builds.all_waiting(len(asked))
        builds.go.set()
        main, main_too, dev, team, dev_diff = await asyncio.gather(*requests)

    assert len(builds.scopes) == 4
    assert main.content == main_too.content
    assert main.json()["hash"] == bed.main
    assert _rego(main) == {"root.rego": "package main\n", "team/team.rego": "package team\n"}
    assert dev.json()["hash"] == bed.dev
    assert _rego(dev) == {"root.rego": "package dev\n", "team/team.rego": "package team\n"}
    assert team.json()["hash"] == bed.main
    assert _rego(team) == {"team/team.rego": "package team\n"}
    assert dev_diff.json()["hash"] == bed.dev
    assert dev_diff.json()["old_hash"] == bed.main
    assert _rego(dev_diff) == {"root.rego": "package dev\n"}


@pytest.mark.asyncio
async def test_each_scope_that_shares_a_full_bundle_for_its_base_hash_logs_it(
    bed: _Bed, builds: _Builds
) -> None:
    """Scopes on one build each log that their base_hash got the full bundle.

    Mutation: logging it in the build names only the scope that started it.
    """
    scopes = [_scope("main", bed.url), _scope("main-too", bed.url)]
    async with bed.client(*scopes) as client:
        with capture_records() as records:
            requests = [
                asyncio.ensure_future(
                    client.get(
                        f"/scopes/{scope.scope_id}/policy", params={"base_hash": "not-a-commit"}
                    )
                )
                for scope in scopes
            ]
            await builds.all_waiting(len(scopes))
            builds.go.set()
            responses = await asyncio.gather(*requests)

    assert len(builds.scopes) == 1
    assert [response.status_code for response in responses] == [200, 200]
    logged = [r["message"] for r in records.deployed if "full policy bundle" in r["message"]]
    assert sorted(logged) == sorted(
        f"Scope {scope_id}: base_hash is not the full hash of a commit in the history of the "
        "scope's branch; serving the full policy bundle"
        for scope_id in ("main", "main-too")
    )


@pytest.mark.asyncio
async def test_a_worker_builds_a_few_bundles_at_once(bed: _Bed, builds: _Builds) -> None:
    """The others wait their turn, and are all served.

    Mutation: building without a turn builds them all at once.
    """
    most = scopes_api._MAX_BUNDLE_BUILDS
    asked = _different_bundles(bed.url, most + 2)
    async with bed.client(*asked) as client:
        requests = [
            asyncio.ensure_future(client.get(f"/scopes/{scope.scope_id}/policy")) for scope in asked
        ]
        await builds.all_waiting(len(asked))
        await until(lambda: builds.running == most)
        # The builds past the turns wait for one, where one let in would start instead.
        turns = scopes_api._bundle_build_slots
        await until(lambda: len(turns._waiters or ()) == len(asked) - most)
        running = builds.running
        builds.go.set()
        responses = await asyncio.gather(*requests)

    assert running == most
    assert builds.most == most
    assert len(builds.scopes) == len(asked)
    assert {response.status_code for response in responses} == {200}


@pytest.mark.asyncio
async def test_a_request_without_a_key_does_not_wait_for_a_turn(bed: _Bed, builds: _Builds) -> None:
    """A scope with no clone gets its 503 while every build turn is taken.

    Mutation: building it in a turn (_build_bundle) holds it until a turn
    is free, past the wait below.
    """
    elsewhere = _scope("elsewhere", str(bed.base_dir / "other-origin"))
    builds.free = {"elsewhere"}
    most = scopes_api._MAX_BUNDLE_BUILDS
    live = _different_bundles(bed.url, most)
    async with bed.client(*live, elsewhere) as client:
        requests = [
            asyncio.ensure_future(client.get(f"/scopes/{scope.scope_id}/policy")) for scope in live
        ]
        await until(lambda: builds.running == most)
        unkeyed = await asyncio.wait_for(client.get("/scopes/elsewhere/policy"), _GIVE_UP_SECONDS)
        running = builds.running
        builds.go.set()
        responses = await asyncio.gather(*requests)

    assert unkeyed.status_code == 503, unkeyed.text
    assert running == most
    assert {response.status_code for response in responses} == {200}


@pytest.mark.asyncio
async def test_a_failed_build_fails_the_requests_that_waited_for_it_and_no_later_one(
    bed: _Bed, builds: _Builds
) -> None:
    """Each request that waited for a build that failed answers 503; the next one builds again.

    Mutation: keeping a failed build for the requests after it answers the
    last one 503 too.
    """
    live = _scope("live", bed.url)
    builds.fail_with = pygit2.GitError("odb: object not found")
    async with bed.client(live) as client:
        requests = [asyncio.ensure_future(client.get("/scopes/live/policy")) for _ in range(3)]
        await builds.all_waiting(3)
        builds.go.set()
        failed = await asyncio.gather(*requests)
        builds.fail_with = None
        later = await client.get("/scopes/live/policy")

    assert [(r.status_code, r.headers.get("retry-after")) for r in failed] == [(503, "5")] * 3
    assert later.status_code == 200, later.text
    assert builds.scopes == ["live", "live"]


@pytest.mark.asyncio
@pytest.mark.parametrize("is_diff", [False, True], ids=["full", "diff"])
async def test_every_request_that_shares_the_build_is_refused_for_a_file_that_is_not_utf8(
    bed: _Bed, builds: _Builds, *, is_diff: bool
) -> None:
    """Each gets a 409 that names the commit, and one line in the log names the file.

    Never the policy without the file: a client that holds the commit before keeps its policy.

    Mutation: leaving the file out answers 200; the 409 of the requests in turn, each with a
    line of its own, fails too.
    """
    refused_commit = bed.commit(b"name-\xe9.rego", b"package app\n")
    params = {"base_hash": bed.main} if is_diff else {}
    live = _scope("live", bed.url)
    async with bed.client(live) as client:
        with capture_records() as logs:
            requests = [
                asyncio.ensure_future(client.get("/scopes/live/policy", params=params))
                for _ in range(3)
            ]
            await builds.all_waiting(3)
            builds.go.set()
            refused = await asyncio.gather(*requests)
        fixed_commit = bed.commit(b"name-e.rego", b"package app\n")
        fixed = await client.get("/scopes/live/policy", params=params)

    assert [answer.status_code for answer in refused] == [409] * 3
    [detail] = {answer.json()["detail"] for answer in refused}
    assert refused_commit in detail
    assert "name-" not in detail
    [error] = [line["message"] for line in logs.emitted if line["level"].name == "ERROR"]
    assert rf"'name-\xe9.rego' in commit {refused_commit}" in error
    assert fixed.json()["hash"] == fixed_commit
    assert _rego(fixed)["name-e.rego"] == "package app\n"
    assert builds.scopes == ["live", "live"]


@pytest.mark.asyncio
async def test_a_client_that_hangs_up_does_not_stop_the_build_for_the_others(
    bed: _Bed, builds: _Builds
) -> None:
    """Mutation: running the build in the request that started it cancels it with that request."""
    live = _scope("live", bed.url)
    async with bed.client(live) as client:
        first = asyncio.ensure_future(client.get("/scopes/live/policy"))
        await builds.all_waiting(1)
        second = asyncio.ensure_future(client.get("/scopes/live/policy"))
        await builds.all_waiting(2)
        first.cancel()
        await loop_turns()
        builds.go.set()
        served = await second

    assert first.cancelled()
    assert served.status_code == 200, served.text
    assert builds.scopes == ["live"]


def test_the_key_is_none_without_a_clone_or_without_the_branch(tmp_path: Path) -> None:
    bed = _Bed(tmp_path)
    elsewhere = _scope("elsewhere", str(tmp_path / "other-origin"))
    missing = _scope("missing", bed.url, branch="nope")

    assert bed.fetcher(elsewhere).bundle_key(None) is None
    assert bed.fetcher(missing).bundle_key(None) is None


def test_the_key_is_what_the_bundle_is_made_of(tmp_path: Path) -> None:
    """The same for scopes with the same source; another for anything that changes the bytes.

    Not the scope: the bundle does not say which scope it is for.
    """
    bed = _Bed(tmp_path)
    main = bed.fetcher(_scope("main", bed.url)).bundle_key(None)

    assert main is not None
    assert bed.fetcher(_scope("main-too", bed.url)).bundle_key(None) == main
    others = [
        bed.fetcher(_scope("main", bed.url)).bundle_key(bed.main),
        bed.fetcher(_scope("main", bed.url, branch="dev")).bundle_key(None),
        bed.fetcher(_scope("main", bed.url, directories=["team"])).bundle_key(None),
    ]
    assert None not in others
    assert len({main, *others}) == 4


def test_the_key_holds_a_base_hash_only_when_the_bundle_is_diffed_from_it(
    tmp_path: Path,
) -> None:
    """Each commit of the branch, its head included, has a key; any other base_hash, that of None.

    Mutation: leaving out the check that the commit is in the branch's
    history gives the other branch's commit a key of its own.
    """
    bed = _Bed(tmp_path)
    main = bed.fetcher(_scope("main", bed.url))
    dev = bed.fetcher(_scope("dev", bed.url, branch="dev"))

    for not_diffed_from in ("", "not-a-commit", bed.main[:12], "0" * 40, bed.dev):
        assert main.bundle_key(not_diffed_from) == main.bundle_key(None)
    assert None not in {dev.bundle_key(None), main.bundle_key(None)}
    assert len({dev.bundle_key(base) for base in (None, bed.main, bed.dev)}) == 3


def test_the_key_changes_with_the_head_of_the_branch(tmp_path: Path) -> None:
    """A fetch that moves the branch makes another key: a request after it waits for no older build.

    Mutation: leaving the head out of the key serves the bundle of the head
    before the fetch.
    """
    bed = _Bed(tmp_path)
    fetcher = bed.fetcher(_scope("main", bed.url))
    before = fetcher.bundle_key(None)
    bed.move("main", bed.dev)

    after = fetcher.bundle_key(None)

    assert before is not None
    assert after is not None
    assert before != after


@pytest.mark.asyncio
async def test_a_build_serves_the_head_of_its_key_while_the_branch_moves(
    bed: _Bed, builds: _Builds
) -> None:
    """Requests that read one head share its build, which serves that head after the branch moved.

    A fetch moves the branch while the build waits. The requests after the
    fetch read the new head: they share a build of their own, which serves it.

    Mutation: making the bundle of the branch head when the build starts,
    not of the head in its key, serves the requests before the fetch the new
    head.
    """
    live = _scope("live", bed.url)
    async with bed.client(live) as client:
        before = [asyncio.ensure_future(client.get("/scopes/live/policy")) for _ in range(2)]
        await builds.all_waiting(2)
        bed.move("main", bed.dev)
        after = [asyncio.ensure_future(client.get("/scopes/live/policy")) for _ in range(2)]
        await builds.all_waiting(4)
        builds.go.set()
        responses = await asyncio.gather(*before, *after)

    assert builds.scopes == ["live", "live"]
    assert [response.json()["hash"] for response in responses] == [
        bed.main,
        bed.main,
        bed.dev,
        bed.dev,
    ]
    first, second, third, fourth = responses
    assert first.content == second.content
    assert third.content == fourth.content
    assert _rego(first) == {"root.rego": "package main\n", "team/team.rego": "package team\n"}
    assert _rego(third) == {"root.rego": "package dev\n", "team/team.rego": "package team\n"}


def test_a_bundle_is_made_of_the_head_it_is_given(tmp_path: Path) -> None:
    """The head a request read before a fetch moved the branch; without one, the branch head now.

    Mutation: making it of the branch head whatever head it is given serves
    the head after the fetch.
    """
    bed = _Bed(tmp_path)
    fetcher = bed.fetcher(_scope("main", bed.url))
    bed.move("main", bed.dev)

    given = fetcher.make_bundle(head=bed.main)
    now = fetcher.make_bundle()

    assert given.hash == bed.main
    assert {m.path: m.rego for m in given.policy_modules}["root.rego"] == "package main\n"
    assert now.hash == bed.dev


def test_a_bundle_of_a_given_head_is_refused_when_the_branch_is_gone(tmp_path: Path) -> None:
    """A branch the clone no longer has gets its refusal, though its old head is still there.

    Mutation: skipping the clone's checks when a head is given serves the
    head of a branch the clone has lost.
    """
    bed = _Bed(tmp_path)
    fetcher = bed.fetcher(_scope("dev", bed.url, branch="dev"))
    clone = pygit2.Repository(str(bed.clone))
    try:
        clone.references.delete("refs/remotes/origin/dev")
    finally:
        clone.free()

    with pytest.raises(BranchHeadNotFoundError):
        fetcher.make_bundle(head=bed.dev)
