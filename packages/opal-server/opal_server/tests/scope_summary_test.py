"""GET /scopes/summary: every stored scope in short, a page at a time.

Whoever writes the scopes compares them with the stored ones: their source,
branch and revision, and the commit this server's clone has of the branch.
GET /scopes answers all of it but the commit, in one answer with every data
entry and credential of every scope.

The route runs here on the real ScopeRepository and RedisDB, over a stand-in
for the Redis client, and on clones that git made. The scopes service it is
given raises at any use, so a route that asked for a fetch would fail.
"""

import asyncio
import base64
import secrets
import shutil
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast, override

import pygit2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.schemas.data import DataSourceConfig, DataSourceEntry
from opal_common.schemas.policy_source import GitHubTokenAuthData, GitPolicyScopeSource
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import capture_records
from opal_server.config import opal_server_config
from opal_server.git_cli import CLONE_ID_MARKER, write_clone_id_marker
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes import summary
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.record_encryption import RecordKeys
from opal_server.tests.conftest import GitOrigin
from opal_server.tests.git_clone import cleared_fetcher_caches, git_clone
from opal_server.tests.scope_fakes import (
    NO_PUBSUB_ENDPOINT,
    UNUSED_SCOPES_SERVICE,
    FixedClaimsAuthenticator,
    git_scope,
)
from opal_server.tests.scope_ids_test import _Redis, _repository
from redis.exceptions import ConnectionError as RedisConnectionError

_URL = "https://git.example.test/policy.git"
_OTHER_URL = "https://git.example.test/other.git"


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path / "base"))
    monkeypatch.setattr(opal_server_config, "SCOPES_SECRETS_KEY", None)
    monkeypatch.setattr(opal_server_config, "SCOPES_SECRETS_OLD_KEYS", [])
    yield from cleared_fetcher_caches()


class _Server:
    """The scope routes on a store, for a caller with ``claims``, or with authentication off."""

    def __init__(self, redis: _Redis | None = None, claims: dict[str, Any] | None = None) -> None:
        self.redis = redis or _Redis()
        self.repository = _repository(self.redis)
        app = FastAPI()
        app.include_router(
            init_scope_router(
                self.repository,
                cast(JWTAuthenticator, FixedClaimsAuthenticator(claims)),
                NO_PUBSUB_ENDPOINT,
                UNUSED_SCOPES_SERVICE,
            ),
            prefix="/scopes",
        )
        self.client = TestClient(app)

    def store(self, *scopes: Scope) -> None:
        for scope in scopes:
            asyncio.run(self.repository.put(scope))

    def store_raw(self, scope_id: str, record: str) -> None:
        self.redis.values[_key(scope_id)] = record.encode()

    def summary(self, **params: str | int) -> dict[str, Any]:
        """The answer, which must be a 200."""
        response = self.client.get("/scopes/summary", params=params)
        assert response.status_code == 200, response.text
        return response.json()


def _key(scope_id: str) -> bytes:
    return f"permit.io/Scope:{scope_id}".encode()


def _ids(page: dict[str, Any]) -> list[str]:
    return [scope["scope_id"] for scope in page["scopes"]]


def _sealed_with_a_lost_key(scope_id: str) -> str:
    """The record of ``scope_id``, sealed with a key that the settings do not give."""
    key = f"lost:{base64.b64encode(secrets.token_bytes(32)).decode()}"
    record = git_scope(scope_id, _URL).model_dump_json().encode()
    return RecordKeys(key, []).seal(scope_id, record)


def _clone_path(url: str = _URL) -> Path:
    return GitPolicyFetcher.repo_clone_path(
        Path(opal_server_config.BASE_DIR), git_scope("any", url).policy
    )


def _clone(origin: GitOrigin, url: str = _URL) -> Path:
    """This server's clone of ``url``, made from ``origin`` as a sync leaves it."""
    path = _clone_path(url)
    path.parent.mkdir(parents=True, exist_ok=True)
    git_clone(origin.url, path)
    write_clone_id_marker(path / ".git", path.name)
    return path


# --- what a scope is listed with ----------------------------------------------


def test_each_scope_is_listed_with_its_source_revision_and_commit(git_origin: GitOrigin) -> None:
    """The whole answer: nothing else is in it, and what is null is there.

    Mutation: leaving out the fields that are None (exclude_none) drops ``commit`` and ``next``;
    always answering ``revision`` adds a null one to scope b. Both fail here.
    """
    server = _Server()
    server.store(
        git_scope("b", _URL, branch="dev"),
        git_scope("a", _URL, branch="master").model_copy(update={"revision": 7}),
        git_scope("c", _OTHER_URL, branch="master"),
    )
    master, dev = git_origin.commit("master"), git_origin.commit("dev")
    _clone(git_origin)

    assert server.summary() == {
        "scopes": [
            {"scope_id": "a", "url": _URL, "branch": "master", "revision": 7, "commit": master},
            {"scope_id": "b", "url": _URL, "branch": "dev", "commit": dev},
            {"scope_id": "c", "url": _OTHER_URL, "branch": "master", "commit": None},
        ],
        "unreadable": [],
        "next": None,
    }


def test_no_stored_scope_is_an_empty_page() -> None:
    assert _Server().summary() == {"scopes": [], "unreadable": [], "next": None}


def test_the_commit_is_what_this_server_has_and_nothing_is_fetched(git_origin: GitOrigin) -> None:
    """A commit the clone has not fetched yet is not told: this server would not serve it."""
    server = _Server()
    server.store(git_scope("a", _URL, branch="master"))
    served = git_origin.commit("master")
    _clone(git_origin)
    git_origin.commit("master")

    assert server.summary()["scopes"][0]["commit"] == served


def test_no_credential_and_no_data_entry_is_shown() -> None:
    """Mutation: answering the URL as stored, or the scope itself, fails here."""
    server = _Server()
    entry = DataSourceEntry(
        url="https://data.example.test/users?token=entry-secret",
        config={"headers": {"Authorization": "Bearer header-secret"}},
        topics=["users"],
        dst_path="/users",
    )
    server.store(
        Scope(
            scope_id="a",
            policy=GitPolicyScopeSource(
                source_type="git",
                url="https://bot:url-secret@git.example.test/policy.git?token=query-secret",
                branch="main",
                auth=GitHubTokenAuthData(token="auth-secret"),
            ),
            data=DataSourceConfig(entries=[entry]),
        )
    )

    response = server.client.get("/scopes/summary")

    assert response.status_code == 200
    assert "secret" not in response.text
    assert "data.example.test" not in response.text
    [scope] = response.json()["scopes"]
    assert scope.keys() == {"scope_id", "url", "branch", "commit"}
    assert scope["url"].startswith("https://***@git.example.test/policy.git")


# --- a commit that cannot be told ---------------------------------------------


def _no_clone(path: Path) -> None:
    shutil.rmtree(path)


def _no_marker(path: Path) -> None:
    """The clone an earlier release made, maybe with another scope's credentials."""
    (path / ".git" / CLONE_ID_MARKER).unlink()


def _no_repository(path: Path) -> None:
    """A directory with the marker of a clone, and no repository in it."""
    (path / ".git" / "HEAD").unlink()


def _no_commit(path: Path) -> None:
    """The branch's ref names a commit the clone does not have."""
    ref = path / ".git" / "refs" / "remotes" / "origin" / "master"
    ref.parent.mkdir(parents=True, exist_ok=True)
    ref.write_text(f"{'1' * 40}\n")


@pytest.mark.parametrize("damage", [_no_clone, _no_marker, _no_repository, _no_commit])
def test_a_clone_that_cannot_serve_the_branch_has_no_commit(
    damage: Callable[[Path], None], git_origin: GitOrigin, make_origin: Callable[[Path], GitOrigin]
) -> None:
    """The scope is listed all the same, and the scopes on other clones keep their commit.

    Mutation: reading the head without asking whether the clone may be served tells a commit for
    the clone without a marker, and catching one kind of error only answers 500 for another.
    """
    server = _Server()
    server.store(git_scope("a", _URL, branch="master"), git_scope("b", _OTHER_URL, branch="master"))
    damage(_clone(git_origin))
    other = make_origin(git_origin.path.with_name("other.git"))
    head = other.commit("master")
    _clone(other, _OTHER_URL)

    scopes = server.summary()["scopes"]

    assert [(s["scope_id"], s["commit"]) for s in scopes] == [("a", None), ("b", head)]


@pytest.mark.parametrize("branch", ["gone", "no..ref", "", "master~1"])
def test_a_branch_the_clone_lacks_has_no_commit(branch: str, git_origin: GitOrigin) -> None:
    """Nor does it take the commit of the scope next to it on the same clone."""
    server = _Server()
    server.store(git_scope("a", _URL, branch=branch), git_scope("b", _URL, branch="master"))
    head = git_origin.commit("master")
    _clone(git_origin)

    scopes = server.summary()["scopes"]

    assert [(s["branch"], s["commit"]) for s in scopes] == [(branch, None), ("master", head)]


# --- pages --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("limit", "pages"),
    [
        (2, [["a", "b"], ["c", "d"]]),
        (3, [["a", "b", "c"], ["d"]]),
        (4, [["a", "b", "c", "d"]]),
        (1000, [["a", "b", "c", "d"]]),
    ],
)
def test_next_leads_through_every_scope_once(limit: int, pages: list[list[str]]) -> None:
    """Mutation: a ``next`` on a last page that is full gives an empty page more, and fails here."""
    server = _Server()
    server.store(*(git_scope(scope_id, _URL) for scope_id in ["c", "a", "d", "b"]))

    answers = [server.summary(limit=limit)]
    while (after := answers[-1]["next"]) is not None:
        answers.append(server.summary(limit=limit, after=after))

    assert [_ids(answer) for answer in answers] == pages


def test_a_scope_that_stays_is_on_one_page_while_others_come_and_go() -> None:
    """Scopes are stored and deleted on both sides of each page's end.

    Mutation: going on from a position in the ids and not from an id leaves scopes out, or lists
    them twice.
    """
    server = _Server()
    staying = ["b", "d", "f", "h"]
    server.store(*(git_scope(scope_id, _URL) for scope_id in [*staying, "a", "g"]))

    pages = [server.summary(limit=2)]
    del server.redis.values[_key("a")]
    server.store(git_scope("c", _URL), git_scope("e", _URL))
    pages.append(server.summary(limit=2, after=pages[-1]["next"]))
    del server.redis.values[_key("g")]
    server.store(git_scope("aa", _URL))
    pages.append(server.summary(limit=2, after=pages[-1]["next"]))
    pages.append(server.summary(limit=2, after=pages[-1]["next"]))

    assert [_ids(page) for page in pages] == [["a", "b"], ["c", "d"], ["e", "f"], ["h"]]
    assert pages[-1]["next"] is None


def test_a_page_reads_its_own_records_only() -> None:
    """Mutation: reading every record and cutting the page out of them fails here."""
    server = _Server()
    server.store(*(git_scope(scope_id, _URL) for scope_id in ["a", "b", "c", "d"]))
    server.redis.gets.clear()

    assert _ids(server.summary(limit=2, after="a")) == ["b", "c"]

    assert server.redis.gets == [_key("b"), _key("c")]


@pytest.mark.parametrize(
    ("after", "listed"), [("b", ["c"]), ("bb", ["c"]), ("", ["a", "c"]), ("c", []), ("z", [])]
)
def test_after_need_not_be_stored_any_more(after: str, listed: list[str]) -> None:
    """The scope a page ended with may be deleted before the next page is asked for."""
    server = _Server()
    server.store(git_scope("a", _URL), git_scope("c", _URL))

    page = server.summary(after=after)

    assert _ids(page) == listed
    assert page["next"] is None


def test_a_page_holds_1000_scopes_unless_fewer_are_asked_for() -> None:
    redis = _Redis(page=1000)
    server = _Server(redis)
    template = git_scope("x", _URL)
    for number in range(1001):
        scope_id = f"s{number:04}"
        server.store_raw(
            scope_id, template.model_copy(update={"scope_id": scope_id}).model_dump_json()
        )

    page = server.summary()

    assert len(page["scopes"]) == 1000
    assert page["next"] == "s0999"
    assert _ids(server.summary(after="s0999")) == ["s1000"]


@pytest.mark.parametrize("limit", ["0", "-1", "1001", "many"])
def test_a_limit_out_of_range_is_refused(limit: str) -> None:
    assert _Server().client.get("/scopes/summary", params={"limit": limit}).status_code == 422


class _DeletedMeanwhile(_Redis):
    """Another server deletes scope b between the read of the ids and of the records."""

    @override
    async def scan(
        self, cursor: int, match: str | bytes | None = None, count: int | None = None
    ) -> tuple[int, list[bytes]]:
        answer = await super().scan(cursor, match, count)
        self.values.pop(_key("b"), None)
        return answer


def test_a_scope_deleted_while_the_page_is_read_is_left_out() -> None:
    """It is gone, so it is not unreadable either, and ``next`` still names the last id."""
    server = _Server(_DeletedMeanwhile(page=1000))
    server.store(*(git_scope(scope_id, _URL) for scope_id in ["a", "b", "c"]))

    page = server.summary(limit=2)

    assert (_ids(page), page["unreadable"], page["next"]) == (["a"], [], "b")


class _LostOnRead(_Redis):
    """Redis answers the names of the keys, and is gone when the records are read."""

    @override
    async def get(self, key: str | bytes) -> bytes | None:
        msg = "Connection closed by server."
        raise RedisConnectionError(msg)


def test_a_store_that_cannot_be_read_is_an_error_and_not_a_page() -> None:
    """A page without the scopes would tell its reader that they are not stored."""
    server = _Server(_LostOnRead())
    server.store(git_scope("a", _URL))

    with pytest.raises(RedisConnectionError):
        server.client.get("/scopes/summary")


# --- records that cannot be read ----------------------------------------------


@pytest.mark.parametrize(
    "record",
    [_sealed_with_a_lost_key("b"), '{"scope_id": "b", "policy": "a-secret"}', "{"],
    ids=["sealed-with-a-lost-key", "not-a-scope", "not-json"],
)
def test_a_record_that_cannot_be_read_is_listed_by_its_id(record: str) -> None:
    """Beside the others, and with an ERROR that names it and shows nothing of the record.

    Mutation: leaving it out (``all`` leaves out a sealed one) or raising for it (``all`` does for
    one that is not a scope) fails here.
    """
    server = _Server()
    server.store(git_scope("a", _URL), git_scope("c", _URL))
    server.store_raw("b", record)

    with capture_records() as captured:
        page = server.summary()

    assert (_ids(page), page["unreadable"], page["next"]) == (["a", "c"], ["b"], None)
    [error] = [r["message"] for r in captured.deployed if r["level"].name == "ERROR"]
    assert error.startswith("1 stored scope record(s) cannot be read")
    assert "'b'" in error
    assert "a-secret" not in error


def test_a_page_of_unreadable_records_alone_leads_on() -> None:
    """Mutation: taking ``next`` from the last scope listed ends the list here."""
    server = _Server()
    server.store_raw("a", "{")
    server.store(git_scope("b", _URL))

    first = server.summary(limit=1)

    assert (first["scopes"], first["unreadable"], first["next"]) == ([], ["a"], "a")
    assert _ids(server.summary(limit=1, after="a")) == ["b"]


# --- who may ask --------------------------------------------------------------


@pytest.mark.parametrize(
    ("claims", "status"),
    [
        ({"peer_type": "datasource"}, 200),
        ({"peer_type": "client"}, 401),
        ({"peer_type": "client", "allowed_scopes": ["a"]}, 401),
        ({"peer_type": "listener"}, 401),
        ({}, 401),
    ],
)
def test_a_datasource_token_only(claims: dict[str, Any], status: int) -> None:
    server = _Server(claims=claims)
    server.store(git_scope("a", _URL))

    response = server.client.get("/scopes/summary")

    assert response.status_code == status
    assert (_URL in response.text) is (status == 200)


def test_a_token_with_allowed_scopes_sees_its_scopes_only() -> None:
    """In no field of any page, and no other scope's record is read for it.

    Mutation: filtering the page instead of the ids answers short pages with the ids of other
    scopes in ``next``, and fails here; so does listing every unreadable record.
    """
    claims = {"peer_type": "datasource", "allowed_scopes": ["b", "d", "f", "missing"]}
    server = _Server(claims=claims)
    server.store(*(git_scope(scope_id, _URL) for scope_id in ["a", "b", "c", "f", "g"]))
    server.store_raw("d", "{")
    server.store_raw("e", "{")
    server.redis.gets.clear()

    first = server.summary(limit=2)
    second = server.summary(limit=2, after=first["next"])

    assert (_ids(first), first["unreadable"], first["next"]) == (["b"], ["d"], "d")
    assert (_ids(second), second["unreadable"], second["next"]) == (["f"], [], None)
    assert server.redis.gets == [_key("b"), _key("d"), _key("f")]


def test_a_token_whose_claim_lists_no_scope_sees_none() -> None:
    server = _Server(claims={"peer_type": "datasource", "allowed_scopes": []})
    server.store(git_scope("a", _URL))

    assert server.summary() == {"scopes": [], "unreadable": [], "next": None}


def test_the_routes_of_a_scope_are_left_alone() -> None:
    """A scope with the id ``summary`` is listed; only its GET is taken by the list."""
    server = _Server()
    server.store(git_scope("a", _URL), git_scope("summary", _URL))

    assert server.client.get("/scopes/a").json()["scope_id"] == "a"
    assert server.client.get("/scopes/missing").status_code == 404
    assert _ids(server.summary()) == ["a", "summary"]


# --- what a page costs --------------------------------------------------------


def test_each_clone_is_opened_once_and_each_branch_looked_up_once(
    git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """However many scopes share them, off the event loop, and no handle is left open.

    Mutation: a look for each scope, or one on the loop's thread, fails here.
    """
    server = _Server()
    server.store(
        *(git_scope(f"m{n}", _URL, branch="master") for n in range(5)),
        *(git_scope(f"d{n}", _URL, branch="dev") for n in range(5)),
        git_scope("o", _OTHER_URL, branch="master"),
    )
    clones = {str(_clone(git_origin)), str(_clone(git_origin, _OTHER_URL))}
    opened: list[str] = []
    freed: list[str] = []
    looks: list[tuple[str, str]] = []
    look_threads: set[int] = set()
    loop_threads: set[int] = set()
    look_up = summary.remote_branch_commit
    read_ids = server.repository.ids

    class _Handle(pygit2.Repository):
        def __init__(self, path: str) -> None:
            super().__init__(path)
            self.opened_at = path
            opened.append(path)

        @override
        def free(self) -> None:
            freed.append(self.opened_at)
            super().free()

    def _look_up(repo: _Handle, remote: str, branch: str) -> pygit2.Commit:
        looks.append((repo.opened_at, branch))
        look_threads.add(threading.get_ident())
        return look_up(repo, remote, branch)

    async def _ids_on_the_loop() -> list[str]:
        loop_threads.add(threading.get_ident())
        return await read_ids()

    monkeypatch.setattr(pygit2, "Repository", _Handle)
    monkeypatch.setattr(summary, "remote_branch_commit", _look_up)
    monkeypatch.setattr(server.repository, "ids", _ids_on_the_loop)

    page = server.summary()

    assert len(page["scopes"]) == 11
    assert all(scope["commit"] for scope in page["scopes"])
    assert len(opened) == 2
    assert set(opened) == clones
    assert sorted(freed) == sorted(opened)
    assert len(looks) == len(set(looks)) == 3
    assert loop_threads
    assert not look_threads & loop_threads
