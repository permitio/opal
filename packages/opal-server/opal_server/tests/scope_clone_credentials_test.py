"""Scope clones keyed by the source's URL and its credentials.

Scopes whose sources have one URL share a clone only when they also have
the same credentials, or none: a scope can never be served, or fetched
into, a clone made with another scope's credentials. The fetch backoff
is kept per clone, so it follows the same key.
"""

import hashlib
import pathlib
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.authentication.signer import JWTSigner
from opal_common.authentication.types import JWTAlgorithm
from opal_common.logger import logger
from opal_common.schemas.policy_source import (
    GitHubTokenAuthData,
    GitPolicyScopeSource,
    NoAuthData,
    SSHAuthData,
    UserPassAuthData,
)
from opal_common.schemas.scopes import Scope
from opal_server import git_fetcher as git_fetcher_module
from opal_server.config import opal_server_config
from opal_server.git_cli import validate_git_cli_settings, write_clone_id_marker
from opal_server.git_fetcher import (
    SOURCE_ID_RE,
    GitPolicyFetcher,
    PolicyFetcherCallbacks,
)
from opal_server.scopes.api import init_scope_router
from opal_server.tests.git_clone import run_git as _git
from opal_server.tests.scope_fakes import UNUSED_SCOPES_SERVICE
from opal_server.tests.scope_fakes import EmptyScopeStore as _Scopes
from opal_server.tests.scoped_topic_subscriptions_test import (
    AUDIENCE,
    ISSUER,
    PRIVATE_KEY,
    _pubsub,
    _token,
)

if TYPE_CHECKING:
    from opal_server.scopes.scope_repository import ScopeRepository

_URL = "https://git.example.test/org/private-policies.git"
_SSH_URL = "git@git.example.test:org/private-policies.git"
_KEY_A = "fake key a"
_KEY_B = "fake key b"

type _Auth = NoAuthData | GitHubTokenAuthData | UserPassAuthData | SSHAuthData


def _source(
    auth: _Auth | None = None, url: str = _URL, branch: str = "main"
) -> GitPolicyScopeSource:
    return GitPolicyScopeSource(
        source_type="git", url=url, branch=branch, auth=auth or NoAuthData()
    )


def _id(source: GitPolicyScopeSource) -> str:
    return GitPolicyFetcher.source_id(source)


def _url_only_id(source: GitPolicyScopeSource) -> str:
    """The clone id of earlier releases, the URL's alone.

    That is with one clone per repository, their default.
    """
    return f"{hashlib.sha256(source.url.encode('utf-8')).hexdigest()}-0"


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (None, None),
        (NoAuthData(), None),
        (GitHubTokenAuthData(token="t-1"), GitHubTokenAuthData(token="t-1")),
        (
            UserPassAuthData(username="u", password="p-1"),
            UserPassAuthData(username="u", password="p-1"),
        ),
        (
            SSHAuthData(username="git", private_key=_KEY_A),
            SSHAuthData(username="git", private_key=_KEY_A, public_key="ssh-ed25519 x"),
        ),
    ],
    ids=["none", "none-and-default", "token", "userpass", "ssh-key"],
)
def test_one_url_with_the_same_credentials_or_none_shares_a_clone(
    first: _Auth | None, second: _Auth | None
) -> None:
    assert _id(_source(first)) == _id(_source(second))


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (None, GitHubTokenAuthData(token="t-1")),
        (GitHubTokenAuthData(token="t-1"), GitHubTokenAuthData(token="t-2")),
        (
            UserPassAuthData(username="u", password="p-1"),
            UserPassAuthData(username="u", password="p-2"),
        ),
        (
            UserPassAuthData(username="u-1", password="p"),
            UserPassAuthData(username="u-2", password="p"),
        ),
        (
            GitHubTokenAuthData(token="same"),
            UserPassAuthData(username="git", password="same"),
        ),
        (None, SSHAuthData(username="git", private_key=_KEY_A)),
        (
            SSHAuthData(username="git", private_key=_KEY_A),
            SSHAuthData(username="git", private_key=_KEY_B),
        ),
        (
            SSHAuthData(username="git", private_key=_KEY_A),
            SSHAuthData(username="deploy", private_key=_KEY_A),
        ),
    ],
    ids=[
        "none-and-token",
        "tokens",
        "passwords",
        "users",
        "token-and-userpass",
        "none-and-ssh-key",
        "ssh-keys",
        "ssh-users",
    ],
)
def test_one_url_with_other_credentials_gets_a_clone_of_its_own(
    first: _Auth | None, second: _Auth
) -> None:
    url = _SSH_URL if isinstance(second, SSHAuthData) else _URL
    assert _id(_source(first, url)) != _id(_source(second, url))


def test_a_source_without_credentials_keeps_the_clone_of_earlier_releases() -> None:
    """At upgrade, only a clone made for a source without credentials is used again.

    A clone made for a source without credentials is found where it was;
    one made with credentials is not used again.
    """
    plain = _source(None)
    with_token = _source(GitHubTokenAuthData(token="t-1"))

    assert _id(plain) == _url_only_id(plain)
    assert _id(with_token) != _url_only_id(with_token)


@pytest.mark.parametrize(
    "auth",
    [
        None,
        GitHubTokenAuthData(token="t-1"),
        UserPassAuthData(username="u", password="p"),
        SSHAuthData(username="git", private_key=_KEY_A),
    ],
    ids=["none", "token", "userpass", "ssh-key"],
)
def test_a_clone_id_keeps_its_form(auth: _Auth | None) -> None:
    """The clone id has the same form as before: a hex digest and a shard.

    The id names a directory and goes in purge messages and logs.
    """
    assert SOURCE_ID_RE.match(_id(_source(auth)))


def test_the_clone_id_is_the_same_in_every_process() -> None:
    """Every pod and worker derives the same id: purges are broadcast by id."""
    code = (
        "from opal_common.schemas.policy_source import GitPolicyScopeSource, "
        "UserPassAuthData\n"
        "from opal_server.git_fetcher import GitPolicyFetcher\n"
        "print(GitPolicyFetcher.source_id(GitPolicyScopeSource(source_type='git', "
        f"url={_URL!r}, branch='main', "
        "auth=UserPassAuthData(username='u', password='p'))))"
    )
    ran = subprocess.run(  # noqa: S603  # this Python, on the test's own code
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )

    assert ran.stdout.strip() == _id(_source(UserPassAuthData(username="u", password="p")))


def test_a_source_s_backoff_holds_only_the_clone_of_its_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(GitPolicyFetcher, "source_backoff", {})
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_BACKOFF_BASE_SECONDS", 60.0)
    failing = GitPolicyFetcher(
        pathlib.Path("/nonexistent"),
        "tenant-b",
        _source(GitHubTokenAuthData(token="revoked")),
        callbacks=PolicyFetcherCallbacks(),
    )
    other = GitPolicyFetcher(
        pathlib.Path("/nonexistent"),
        "tenant-a",
        _source(GitHubTokenAuthData(token="valid")),
        callbacks=PolicyFetcherCallbacks(),
    )

    failing._record_source_failure(RuntimeError("authentication failed"))

    assert failing._backoff_entry() is not None
    assert other._backoff_entry() is None


# --- the routes -----------------------------------------------------------------


@pytest.fixture
def served(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """Scope tenant-b on a private repository, its clone in place, behind authenticated routes.

    The repository is fetched with tenant-b's token.
    """
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    for name in ("repos", "repos_last_fetched", "repo_locks", "source_backoff"):
        monkeypatch.setattr(GitPolicyFetcher, name, {})
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 0.0)
    # No wait for a fresh fetch of a request without base_hash: these requests
    # are about which clone a scope is served (scope_policy_fresh_fetch_test).
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS", 0.0)
    source = _source(GitHubTokenAuthData(token="tenant-b-token"))
    upstream = tmp_path / "upstream"
    _git("init", "-q", "-b", "main", str(upstream))
    (upstream / "policy.rego").write_text('package b\nsecret := "tenant-b-only"\n')
    _git("add", ".", cwd=upstream)
    _git("commit", "-q", "-m", "tenant b", cwd=upstream)
    clone = GitPolicyFetcher.repo_clone_path(tmp_path, source)
    clone.parent.mkdir(parents=True)
    _git("clone", "-q", "--no-checkout", str(upstream), str(clone))
    _git("remote", "set-url", "origin", _URL, cwd=clone)
    write_clone_id_marker(clone / ".git", clone.name)
    scopes = _Scopes()
    scopes.stored["tenant-b"] = Scope(scope_id="tenant-b", policy=source, data={"entries": []})
    signer = JWTSigner(
        private_key=PRIVATE_KEY,
        public_key=PRIVATE_KEY.public_key(),
        algorithm=JWTAlgorithm.RS256,
        audience=AUDIENCE,
        issuer=ISSUER,
    )
    app = FastAPI()
    app.include_router(
        init_scope_router(
            cast("ScopeRepository", scopes),
            JWTAuthenticator(signer),
            _pubsub().endpoint,
            UNUSED_SCOPES_SERVICE,
        ),
        prefix="/scopes",
    )
    return TestClient(app)


@pytest.mark.parametrize(
    "auth",
    [
        {"auth_type": "none"},
        {"auth_type": "github_token", "token": "a-guess"},
    ],
    ids=["no-credentials", "other-token"],
)
def test_a_scope_on_another_scope_s_url_is_not_served_its_clone(
    served: TestClient, auth: dict[str, str]
) -> None:
    """A scope stored with another tenant's URL is not served the clone that tenant's token fetched.

    A token held to tenant-a stores tenant-a with tenant-b's URL: the policy
    route does not serve the clone tenant-b's token fetched.
    """
    own = {"Authorization": "Bearer " + _token(peer_type="datasource", allowed_scopes=["tenant-a"])}
    put = served.put(
        "/scopes",
        headers=own,
        json={
            "scope_id": "tenant-a",
            "policy": {
                "source_type": "git",
                "url": _URL,
                "auth": auth,
                "branch": "main",
            },
            "data": {"entries": []},
        },
    )
    assert put.status_code == 201, put.text

    client = {"Authorization": "Bearer " + _token(peer_type="client", allowed_scopes=["tenant-a"])}
    got = served.get("/scopes/tenant-a/policy", headers=client)

    assert "tenant-b-only" not in got.text
    assert got.status_code != 200 or not got.json().get("policy_modules")


def test_the_scope_whose_credentials_made_the_clone_is_still_served(served: TestClient) -> None:
    client = {"Authorization": "Bearer " + _token(peer_type="client", allowed_scopes=["tenant-b"])}
    got = served.get("/scopes/tenant-b/policy", headers=client)

    assert got.status_code == 200, got.text
    assert "tenant-b-only" in got.text


def test_clones_per_credentials_is_on_by_default() -> None:
    entry = opal_server_config.entries["SCOPES_GIT_CLONE_PER_CREDENTIALS"]

    assert entry.default is True


@pytest.mark.parametrize(
    "auth",
    [
        GitHubTokenAuthData(token="t-1"),
        UserPassAuthData(username="u", password="p"),
        SSHAuthData(username="git", private_key=_KEY_A),
    ],
    ids=["token", "userpass", "ssh-key"],
)
def test_with_the_setting_off_every_source_keeps_the_url_only_clone(
    auth: _Auth, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_PER_CREDENTIALS", False)
    url = _SSH_URL if isinstance(auth, SSHAuthData) else _URL
    source = _source(auth, url)

    assert _id(source) == _url_only_id(source) == _id(_source(None, url))


@pytest.mark.parametrize("on", [True, False])
@pytest.mark.parametrize("scopes", [True, False])
def test_a_scopes_server_warns_at_start_with_the_setting_off(
    monkeypatch: pytest.MonkeyPatch, *, on: bool, scopes: bool
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES", scopes)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_PER_CREDENTIALS", on)
    warnings: list[str] = []
    sink = logger.add(lambda m: warnings.append(m.record["message"]), level="WARNING")
    try:
        validate_git_cli_settings()
    finally:
        logger.remove(sink)

    named = [w for w in warnings if "SCOPES_GIT_CLONE_PER_CREDENTIALS" in w]
    assert len(named) == (1 if scopes and not on else 0), warnings


def test_a_password_is_stretched_once_per_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """The PBKDF2 of a userpass source runs once, however many times the id is read.

    A token or a key is hashed once each time, which costs nothing.
    """
    runs: list[tuple[Any, ...]] = []
    real = git_fetcher_module.hashlib.pbkdf2_hmac

    def _counting(*args: Any, **kwargs: Any) -> bytes:
        runs.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(git_fetcher_module.hashlib, "pbkdf2_hmac", _counting)
    git_fetcher_module._stretched_passwords.clear()
    for _ in range(1000):
        _id(_source(UserPassAuthData(username="u", password="p-unique")))
        _id(_source(GitHubTokenAuthData(token="t-unique")))
        _id(_source(SSHAuthData(username="git", private_key=_KEY_B), _SSH_URL))

    assert len(runs) == 1
    # SHA-256, 100,000 rounds, salted with the URL: an id in a log or a
    # directory name is no cheaper to guess a password from than that.
    assert runs[0] == (
        "sha256",
        b"p-unique",
        f"opal-scope-clone:{_URL}".encode(),
        100_000,
    )
