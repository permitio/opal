"""Scope route logs must redact a remote URL's auth carried in git errors.

The scope routes log the exception that failed a bundle build or a record
read. Git errors can quote the remote verbatim
(``https://user:pw@host/repo.git``), and loguru keeps bound kwargs in
``record["extra"]``, which a ``serialize=True`` sink prints as-is. Each case
checks a text sink and a ``serialize=True`` sink.
"""

from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager
from pathlib import Path
from typing import Never, cast

import pytest
import redis.exceptions
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastapi_websocket_pubsub import PubSubEndpoint
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_common.tests.redaction_fixtures import capture_logs
from opal_server.config import opal_server_config
from opal_server.git_fetcher import (
    BranchHeadNotFoundError,
    CloneNotPopulatedError,
    GitPolicyFetcher,
)
from opal_server.scopes import api as scopes_api_module
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.scope_repository import ScopeNotFoundError, ScopeRepository
from opal_server.scopes.service import ScopesService
from opal_server.tests.scope_fakes import DisabledAuthenticator as FakeAuthenticator
from opal_server.tests.scope_fakes import PutNewOnPut
from opal_server.tests.scope_policy_clone_wait_test import fetches_work

type _MakeBundle = Callable[[GitPolicyFetcher, str | None], Never]


FAKE_KEY = "FAKE-KEY-123"
FAKE_REMOTE = f"https://fakeuser:{FAKE_KEY}@git.example.com/org/policy.git"
GIT_ERROR_TEXT = f"failed to fetch {FAKE_REMOTE}"


class FakeScopeRepository(PutNewOnPut):
    def __init__(self, scopes: Iterable[Scope], get_error: Exception | None = None) -> None:
        self._scopes = {s.scope_id: s for s in scopes}
        self._get_error = get_error

    async def get(self, scope_id: str) -> Scope:
        if self._get_error is not None:
            raise self._get_error
        if scope_id not in self._scopes:
            raise ScopeNotFoundError(scope_id)
        return self._scopes[scope_id]

    async def put(self, scope: Scope) -> None:
        self._scopes[scope.scope_id] = scope

    async def all(self) -> list[Scope]:
        return list(self._scopes.values())


class FakePubSub:
    async def publish(self, topics: str | list[str], data: object = None) -> None:
        del topics, data  # takes every publish and keeps nothing


@contextmanager
def _captured_logs() -> Generator[tuple[list[str], list[str]]]:
    with capture_logs() as logs:
        yield logs.text, logs.serialized


def _scope(scope_id: str) -> Scope:
    return Scope(
        scope_id=scope_id,
        policy=GitPolicyScopeSource(
            source_type="git",
            url=f"https://git.example.com/org/{scope_id}.git",
            auth=NoAuthData(),
        ),
    )


def _client(repo: FakeScopeRepository, base_dir: Path) -> TestClient:
    scopes = cast(ScopeRepository, repo)
    # Only the scope delete route uses the service's endpoint; these tests do not delete.
    service = ScopesService(base_dir=base_dir, scopes=scopes, pubsub_endpoint=PubSubEndpoint())
    app = FastAPI()
    app.include_router(
        init_scope_router(
            scopes,
            cast(JWTAuthenticator, FakeAuthenticator()),
            cast(PubSubEndpoint, FakePubSub()),
            service,
        ),
        prefix="/scopes",
    )
    return TestClient(app)


def _assert_logged_and_redacted(text: list[str], serialized: list[str], fragment: str) -> None:
    """The line with ``fragment`` gives the error's type and its message, the auth masked."""
    matching = [line for line in serialized if fragment in line]
    assert matching, f"no log line containing {fragment!r}: {serialized}"
    assert "Error: failed to fetch https://***@git.example.com/org/policy.git" in matching[0]
    for output in (text, serialized):
        assert FAKE_KEY not in "\n".join(output)


def _raise_always(error: Exception) -> _MakeBundle:
    def make_bundle(
        _self: GitPolicyFetcher, _base_hash: str | None, *, head: str | None = None
    ) -> Never:
        del head  # the route passes it by keyword; it fails whatever it is given
        raise error

    return make_bundle


def _not_populated_then(error: Exception) -> _MakeBundle:
    """First attempt: clone not populated yet; every later attempt: ``error``."""
    calls: list[str | None] = []

    def make_bundle(
        _self: GitPolicyFetcher, base_hash: str | None, *, head: str | None = None
    ) -> Never:
        del head  # the route passes it by keyword; the attempt count decides
        calls.append(base_hash)
        if len(calls) == 1:
            msg = "clone not populated"
            raise CloneNotPopulatedError(msg)
        raise error

    return make_bundle


@pytest.fixture(autouse=True)
def _base_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 0)


@pytest.mark.parametrize(
    ("requested_scope", "make_bundle", "status_code", "fragment"),
    [
        (
            "live",
            _raise_always(BranchHeadNotFoundError(GIT_ERROR_TEXT)),
            409,
            "bundle unavailable",
        ),
        (
            "live",
            _raise_always(OSError(GIT_ERROR_TEXT)),
            503,
            "is live but its clone is unavailable",
        ),
        (
            "live",
            _raise_always(CloneNotPopulatedError(GIT_ERROR_TEXT)),
            503,
            "clone is not populated yet",
        ),
        (
            "missing",
            _raise_always(OSError(GIT_ERROR_TEXT)),
            503,
            "Default-scope bundle for missing is temporarily unavailable (",
        ),
        (
            "missing",
            _raise_always(CloneNotPopulatedError(GIT_ERROR_TEXT)),
            503,
            "temporarily unavailable after waiting",
        ),
        (
            "missing",
            _raise_always(BranchHeadNotFoundError(GIT_ERROR_TEXT)),
            503,
            "Default-scope bundle for missing is unavailable",
        ),
    ],
    ids=[
        "branch_head_not_found",
        "clone_unavailable",
        "clone_not_populated",
        "default_scope_unavailable",
        "default_scope_not_populated",
        "default_scope_branch_head_not_found",
    ],
)
def test_policy_bundle_error_logs_redact_remote_auth(
    *,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    requested_scope: str,
    make_bundle: _MakeBundle,
    status_code: int,
    fragment: str,
) -> None:
    repo = FakeScopeRepository([_scope("live"), _scope("default")])
    monkeypatch.setattr(GitPolicyFetcher, "make_bundle", make_bundle)
    fetches_work(monkeypatch)

    with _captured_logs() as (text, serialized):
        response = _client(repo, tmp_path).get(f"/scopes/{requested_scope}/policy")

    assert response.status_code == status_code
    _assert_logged_and_redacted(text, serialized, fragment)


def test_clone_wait_failure_log_redacts_remote_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wait logs, redacted, the exception that ended it.

    The wait logs the exception that ended it when a later attempt fails for
    a reason other than the clone still being empty.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 5)
    monkeypatch.setattr(scopes_api_module, "_CLONE_WAIT_POLL_SECONDS", 0.01)
    monkeypatch.setattr(
        GitPolicyFetcher, "make_bundle", _not_populated_then(OSError(GIT_ERROR_TEXT))
    )
    repo = FakeScopeRepository([_scope("live")])

    with _captured_logs() as (text, serialized):
        response = _client(repo, tmp_path).get("/scopes/live/policy")

    assert response.status_code == 503
    _assert_logged_and_redacted(text, serialized, "before failing")


def test_put_scope_unreadable_previous_record_log_redacts_remote_auth(tmp_path: Path) -> None:
    repo = FakeScopeRepository([], get_error=RuntimeError(GIT_ERROR_TEXT))

    with _captured_logs() as (text, serialized):
        response = _client(repo, tmp_path).put("/scopes", json=_scope("live").model_dump())

    assert response.status_code == 201
    _assert_logged_and_redacted(text, serialized, "skipping repoint purge")


def test_put_scope_unreadable_previous_record_log_gives_a_redis_errors_message(
    tmp_path: Path,
) -> None:
    """The log line gives a Redis error's message, which its repr leaves out.

    From redis-py 7.2 on, a Redis error's repr is its kind and class alone
    (``network:ConnectionError``), without the message.
    """
    error = redis.exceptions.ConnectionError("Connection closed by server.")
    repo = FakeScopeRepository([], get_error=error)

    with _captured_logs() as (text, _):
        response = _client(repo, tmp_path).put("/scopes", json=_scope("live").model_dump())

    assert response.status_code == 201
    (line,) = [line for line in text if "skipping repoint purge" in line]
    assert "ConnectionError: Connection closed by server." in line
