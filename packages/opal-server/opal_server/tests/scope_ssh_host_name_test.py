"""A scope source's host must be one host name, not a list of hosts or a pattern.

It must be one host name: no host that ssh's known_hosts reads as a list of
hosts or a pattern.

A host key is recorded under the host the URL names, and a known_hosts line
named ``a.example,github.com`` is a key for both hosts. Such a host is
refused at PUT /scopes and before every clone or fetch, whatever the
settings.
"""

from typing import TYPE_CHECKING, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opal_common.schemas.policy_source import (
    GitPolicyScopeSource,
    NoAuthData,
)
from opal_common.schemas.scopes import Scope
from opal_server.config import opal_server_config
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.scope_repository import ScopeNotFoundError
from opal_server.scopes.service import ScopesService
from opal_server.scopes.source_url import (
    ScopeSourceRefusedError,
    SourceKind,
    check_stored_source,
    classify_source_url,
    source_url_refusal,
)
from opal_server.tests.scope_fakes import DisabledAuthenticator as _Authenticator
from opal_server.tests.scope_fakes import RecordingPubSub as _PubSub

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi_websocket_pubsub import PubSubEndpoint
    from opal_common.authentication.deps import JWTAuthenticator
    from opal_server.scopes.scope_repository import ScopeRepository

_LISTS = [
    "ssh://git@a.example,github.com/x.git",
    "ssh://git@a.example,github.com:2222/x.git",
    "git+ssh://a.example,github.com/x.git",
    "git@a.example,github.com:x.git",
    "a.example,github.com:x.git",
    "ssh://git@[a.example,github.com]:22/x.git",
    "git@[a.example,github.com:2222]:x.git",
    "ssh://git@a%2Cb.example/x.git",
    "ssh://git@a%,github.com/x.git",
    "https://a.example,github.com/x.git",
    "git://a.example,github.com/x.git",
]
_PATTERNS = [
    "ssh://git@*.example.com/x.git",
    "ssh://git@host?.example.com/x.git",
    "ssh://git@!github.com/x.git",
    "ssh://git@host|1/x.git",
    "ssh://git@host#1/x.git",
    "ssh://git@a[b.example/x.git",
    "ssh://git@ab].example/x.git",
    "ssh://git@a b.example/x.git",
    "git@*.example.com:x.git",
    "git@a b:x.git",
]


@pytest.mark.parametrize("url", _LISTS + _PATTERNS)
def test_a_host_known_hosts_reads_as_a_list_or_a_pattern_is_refused(
    url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Such a host is refused whatever the settings.

    Whatever the settings: with every refusal that a setting decides
    switched off, and without SCOPES_GIT_ALLOWED_HOSTS. (A few of these URLs
    do not parse as URLs either, which is the reason given for them.).
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOWED_HOSTS", [])

    assert classify_source_url(url).kind is SourceKind.UNSUPPORTED
    assert source_url_refusal(url) is not None


@pytest.mark.parametrize("url", [_LISTS[0], _LISTS[3], _LISTS[7], _PATTERNS[0]])
def test_the_refusal_says_why(url: str) -> None:
    assert source_url_refusal(url) == (
        "names a host holding a comma, whitespace or one of * ? ! [ ] | #, which "
        "ssh's known_hosts reads as a list of hosts or a pattern: a scope's source "
        "names one host"
    )


@pytest.mark.parametrize(
    "url",
    [
        "ssh://git@github.com/org/repo.git",
        "ssh://git@github.com:2222/org/repo.git",
        "git@github.com:org/repo.git",
        "ssh://git@[2001:db8::1]:2222/repo.git",
        "ssh://[2001:DB8::1]/repo.git",
        "git@[2001:db8::1]:repo.git",
        "[host.example.com:2222]:repo.git",
        "ssh://a,b@github.com/org/repo.git",
        "https://github.com/org/repo.git?x=a,b",
        "https://github.com/org/a,b*?[x].git",
        "git@github.com:org/a,b*.git",
    ],
)
def test_one_host_name_or_address_is_taken(url: str) -> None:
    """A comma or a pattern character in the user or the path is no host's."""
    assert classify_source_url(url).kind is SourceKind.REMOTE
    assert source_url_refusal(url) is None


def test_a_stored_source_with_such_a_host_is_refused_before_an_op() -> None:
    with pytest.raises(ScopeSourceRefusedError, match="known_hosts"):
        check_stored_source(_LISTS[0])


# --- PUT /scopes ---------------------------------------------------------------


class _Scopes:
    def __init__(self) -> None:
        self.scopes: dict[str, Scope] = {}

    async def get(self, scope_id: str) -> Scope:
        if scope_id not in self.scopes:
            raise ScopeNotFoundError(scope_id)
        return self.scopes[scope_id]

    async def all(self) -> list[Scope]:
        return list(self.scopes.values())

    async def put(self, scope: Scope) -> None:
        self.scopes[scope.scope_id] = scope


@pytest.mark.parametrize("url", [_LISTS[0], _LISTS[3], _PATTERNS[0]])
def test_put_refuses_such_a_host_and_stores_nothing(
    url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    store, pubsub = _Scopes(), _PubSub()
    scopes = cast("ScopeRepository", store)
    endpoint = cast("PubSubEndpoint", pubsub)
    service = ScopesService(base_dir=tmp_path, scopes=scopes, pubsub_endpoint=endpoint)
    authenticator = cast("JWTAuthenticator", _Authenticator())
    app = FastAPI()
    app.include_router(
        init_scope_router(scopes, authenticator, endpoint, service), prefix="/scopes"
    )
    scope = Scope(
        scope_id="s1",
        policy=GitPolicyScopeSource(source_type="git", url=url, branch="main", auth=NoAuthData()),
    )

    response = TestClient(app).put("/scopes", json=scope.model_dump())

    assert response.status_code == 422, response.text
    assert "known_hosts" in response.json()["detail"]["error"]
    assert store.scopes == {}
    assert pubsub.published == []
