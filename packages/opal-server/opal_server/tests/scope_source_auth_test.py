"""PUT /scopes refuses auth a source cannot use for its URL.

Only HTTP takes a user and password: a scope with them on an SSH, scp-like,
git:// or file:// URL could never fetch. Nor does ssh take a token: a scope
with one on an SSH URL could never fetch. An SSH username is used only for
an SSH URL that names no user, and cannot be one ssh would read as
something else. Such a scope is refused with 422 and nothing is stored. One
stored before the check fails its syncs with the same reason.

An SSH key on a URL that is not an SSH one is not used, and is not refused:
such a scope syncs a repository that needs no key. PUT logs a WARNING.
"""

from typing import TYPE_CHECKING

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from opal_common.logger import logger
from opal_common.schemas.policy_source import (
    GitHubTokenAuthData,
    GitPolicyScopeSource,
    NoAuthData,
    SSHAuthData,
    UserPassAuthData,
)
from opal_common.schemas.scopes import Scope
from opal_server.config import opal_server_config
from opal_server.tests.scope_branch_not_a_ref_test import _client, _PubSub, _Scopes

if TYPE_CHECKING:
    from pathlib import Path

    import httpx2
    from loguru import Record

_PASSWORD = "pw-never-in-a-reply"
# A real key: PUT /scopes checks an SSH key before it checks the username.
_KEY = (
    Ed25519PrivateKey.generate()
    .private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.OpenSSH,
        serialization.NoEncryption(),
    )
    .decode()
)

type _Auth = NoAuthData | SSHAuthData | GitHubTokenAuthData | UserPassAuthData


def _scope(scope_id: str, url: str, auth: _Auth | None = None) -> Scope:
    return Scope(
        scope_id=scope_id,
        policy=GitPolicyScopeSource(
            source_type="git",
            url=url,
            branch="main",
            auth=auth or UserPassAuthData(username="alice", password=_PASSWORD),
        ),
    )


def _assert_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str, auth: _Auth | None, error: str
) -> None:
    """Check the refusal for a new scope and for an update of a stored one.

    For a new scope and for an update of a stored one: 422 with ``error``,
    the stored record unchanged and nothing published.
    """
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    stored = _scope("s-stored", "https://git.example.com/org/policy.git")
    store = _Scopes([stored])
    pubsub = _PubSub()
    client = _client(store, pubsub, tmp_path)

    for scope_id in ("s-new", "s-stored"):
        response = client.put("/scopes", json=_scope(scope_id, url, auth).model_dump())

        assert response.status_code == 422, response.text
        assert response.json() == {"detail": {"error": error}}
        assert _PASSWORD not in response.text
    assert store.scopes == {"s-stored": stored}
    assert pubsub.published == []


@pytest.mark.parametrize(
    "url",
    [
        "ssh://git.example.com/org/policy.git",
        "git@git.example.com:org/policy.git",
        "git.example.com:org/policy.git",
        "git://git.example.com/org/policy.git",
        "file:///srv/policy.git",
    ],
    ids=["ssh-url", "scp-like", "scp-like-with-no-user", "git", "file"],
)
def test_put_scope_refuses_userpass_auth_on_a_url_that_is_not_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    _assert_refused(tmp_path, monkeypatch, url, None, "userpass auth needs an http(s) URL")


@pytest.mark.parametrize(
    "url",
    ["ssh://git@git.example.com/org/policy.git", "git@git.example.com:org/policy.git"],
    ids=["ssh-url", "scp-like"],
)
def test_put_scope_refuses_a_token_on_an_ssh_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    """Ssh is given no token: such a scope could never fetch."""
    _assert_refused(
        tmp_path,
        monkeypatch,
        url,
        GitHubTokenAuthData(token=_PASSWORD),
        "github_token auth needs an http(s) URL",
    )


@pytest.mark.parametrize(
    "username",
    [
        # ssh would read it as an option.
        "-oProxyCommand=x",
        # git reads the host in the brackets after a leading [ or an @[, and
        # hands ssh that host instead of the URL's.
        "[name.example]",
        "a@[name.example]",
    ],
)
@pytest.mark.parametrize(
    "url", ["ssh://git.example.com/org/policy.git", "git.example.com:org/policy.git"]
)
def test_put_scope_refuses_an_ssh_username_ssh_would_read_otherwise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str, username: str
) -> None:
    """A URL that names no user would be given this username."""
    _assert_refused(
        tmp_path,
        monkeypatch,
        url,
        SSHAuthData(username=username, private_key=_KEY),
        "the source's SSH username cannot be given to ssh as it is; "
        "name the user in the URL instead",
    )


@pytest.mark.parametrize(
    ("url", "auth"),
    [
        ("https://git.example.com/org/policy.git", None),
        ("http://git.example.com:8080/org/policy.git", None),
        ("HTTPS://git.example.com/org/policy.git", None),
        (
            "https://git.example.com/org/policy.git",
            GitHubTokenAuthData(token=_PASSWORD),
        ),
        (
            "ssh://git@git.example.com/org/policy.git",
            SSHAuthData(username="-oProxyCommand=x", private_key=_KEY),
        ),
        (
            "ssh://git.example.com/org/policy.git",
            SSHAuthData(username="git", private_key=_KEY),
        ),
    ],
    ids=[
        "userpass-https",
        "userpass-http",
        "userpass-https-in-capitals",
        "token-https",
        "ssh-username-unused",
        "ssh-username",
    ],
)
def test_put_scope_takes_auth_the_source_can_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str, auth: _Auth | None
) -> None:
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    store = _Scopes([])
    scope = _scope("s1", url, auth)

    response, warnings = _put_and_warnings(store, tmp_path, scope)

    assert response.status_code == 201, response.text
    assert store.scopes == {"s1": scope}
    assert not [w for w in warnings if "SSH key" in w], warnings


@pytest.mark.parametrize(
    "url",
    [
        "https://git.example.com/org/policy.git",
        "git://git.example.com/org/policy.git",
        "file:///srv/policy.git",
    ],
    ids=["https", "git", "file"],
)
def test_put_scope_takes_an_ssh_key_its_url_does_not_use_and_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    """Git reaches the URL without ssh, so the key is not used.

    Not refused: such a scope syncs a repository that needs no key, as it did before.
    """
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    store = _Scopes([])
    scope = _scope("s1", url, SSHAuthData(username="git", private_key=_KEY))

    response, warnings = _put_and_warnings(store, tmp_path, scope)

    assert response.status_code == 201, response.text
    assert store.scopes == {"s1": scope}
    unused = [w for w in warnings if "SSH key" in w]
    assert len(unused) == 1, warnings
    assert "s1" in unused[0]
    assert "not an SSH URL" in unused[0]
    assert _KEY not in unused[0]


def _put_and_warnings(
    store: _Scopes, tmp_path: Path, scope: Scope
) -> tuple[httpx2.Response, list[str]]:
    """The reply to a PUT of ``scope``, and the WARNING lines it logged."""
    records: list[Record] = []
    sink = logger.add(lambda m: records.append(m.record), level="WARNING")
    try:
        response = _client(store, _PubSub(), tmp_path).put("/scopes", json=scope.model_dump())
    finally:
        logger.remove(sink)
    return response, [r["message"] for r in records if r["level"].name == "WARNING"]
