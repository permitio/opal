"""A scope whose stored source this release refuses is not served.

A scope stored with a source this release refuses (a path on the
server's disk without SCOPES_GIT_ALLOW_LOCAL_SOURCES, a host on the
server itself or its link without SCOPES_GIT_ALLOW_LOCAL_ADDRESSES, a
host not in SCOPES_GIT_ALLOWED_HOSTS), before this release or while a
setting allowed it, keeps the clone made then: each sync is refused
before git runs, and leaves the clone as it is. GET /scopes/{scope_id}/policy answers such a scope 503, whatever its
clone holds, and logs why at ERROR, naming the setting; so does the
default scope's bundle, served for an unknown scope id. POLICY_REPO_URL
is not checked, as a sync does not check it. The check reads the URL
alone: no host name is resolved on the request path.
"""

import socket
import subprocess
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import capture_records
from opal_server.config import opal_server_config
from opal_server.git_cli import write_clone_id_marker
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.scope_repository import ScopeNotFoundError

BRANCH = "main"
POLICY = 'package x\n\nanswer := "from the clone"\n'
LOCAL_SOURCES = "OPAL_SCOPES_GIT_ALLOW_LOCAL_SOURCES"
LOCAL_ADDRESSES = "OPAL_SCOPES_GIT_ALLOW_LOCAL_ADDRESSES"


class _Scopes:
    def __init__(self, scopes):
        self.scopes = {s.scope_id: s for s in scopes}

    async def get(self, scope_id):
        if scope_id not in self.scopes:
            raise ScopeNotFoundError(scope_id)
        return self.scopes[scope_id]

    async def all(self):
        return list(self.scopes.values())


class _PubSub:
    def __init__(self):
        self.published = []

    async def publish(self, topics, data=None):
        self.published.append((topics, data))


class _Authenticator:
    enabled = False

    def __call__(self):
        return {}


def _git(*args, cwd=None):
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@e", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def origin(tmp_path) -> Path:
    path = tmp_path / "server-side-repo"
    _git("init", "-q", "-b", BRANCH, str(path))
    (path / "x.rego").write_text(POLICY)
    _git("add", ".", cwd=path)
    _git("commit", "-q", "-m", "c", cwd=path)
    return path


@pytest.fixture(autouse=True)
def _settings(tmp_path, monkeypatch):
    """As a server upgraded to this release runs by default: neither local
    sources nor local addresses allowed, and no allow-list."""
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path / "opal"))
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_SOURCES", False)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", False)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOWED_HOSTS", [])
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", "")
    GitPolicyFetcher.reset_caches()
    yield
    GitPolicyFetcher.reset_caches()


def _stored_with_clone(scope_id: str, url: str, origin: Path) -> Scope:
    """A scope on ``url``, with a clone of it (of ``origin``, whatever ``url``
    says) that this release made while a setting allowed the source: its
    CLONE_ID_MARKER is there, so only the source check keeps it from being
    served."""
    source = GitPolicyScopeSource(
        source_type="git", url=url, branch=BRANCH, auth=NoAuthData()
    )
    clone = GitPolicyFetcher.repo_clone_path(Path(opal_server_config.BASE_DIR), source)
    clone.parent.mkdir(parents=True, exist_ok=True)
    _git("clone", "-q", "--no-checkout", str(origin), str(clone))
    write_clone_id_marker(clone / ".git", clone.name)
    return Scope(scope_id=scope_id, policy=source)


def _client(*scopes: Scope) -> TestClient:
    app = FastAPI()
    app.include_router(
        init_scope_router(_Scopes(scopes), _Authenticator(), _PubSub(), None),
        prefix="/scopes",
    )
    return TestClient(app)


def _errors(logs):
    return [r["message"] for r in logs.emitted if r["level"].name == "ERROR"]


def _sources(origin: Path):
    return {
        "a path on the server's disk": (str(origin), LOCAL_SOURCES),
        "a file:// URL": (f"file://{origin}", LOCAL_SOURCES),
        "a loopback address": ("http://127.0.0.1:9/policy.git", LOCAL_ADDRESSES),
        "a cloud metadata address": (
            "https://169.254.169.254/policy.git",
            LOCAL_ADDRESSES,
        ),
        "the name localhost": ("ssh://git@localhost/policy.git", LOCAL_ADDRESSES),
    }


_SOURCE_NAMES = [
    "a path on the server's disk",
    "a file:// URL",
    "a loopback address",
    "a cloud metadata address",
    "the name localhost",
]


@pytest.mark.parametrize("kind", _SOURCE_NAMES)
def test_a_scope_whose_source_is_refused_is_not_served(kind, origin):
    url, setting = _sources(origin)[kind]
    http = _client(_stored_with_clone("s", url, origin))

    with capture_records() as logs:
        answer = http.get("/scopes/s/policy")

    assert answer.status_code == 503, answer.text
    assert "from the clone" not in answer.text
    assert answer.headers.get("Retry-After")
    [error] = [e for e in _errors(logs) if "is not served" in e]
    assert "s" in error and setting in error, error
    assert str(origin) not in error and url not in error, error


@pytest.mark.parametrize("kind", _SOURCE_NAMES)
def test_the_setting_that_allows_the_source_serves_it(kind, origin, monkeypatch):
    url, setting = _sources(origin)[kind]
    monkeypatch.setattr(opal_server_config, setting.removeprefix("OPAL_"), True)
    http = _client(_stored_with_clone("s", url, origin))

    answer = http.get("/scopes/s/policy")

    assert answer.status_code == 200, answer.text
    assert [m["rego"] for m in answer.json()["policy_modules"]] == [POLICY]


def test_a_host_the_allow_list_leaves_out_is_not_served(origin, monkeypatch):
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOWED_HOSTS", ["github.com"])
    http = _client(
        _stored_with_clone("s", "https://git.example.test/org/policy.git", origin)
    )

    with capture_records() as logs:
        answer = http.get("/scopes/s/policy")

    assert answer.status_code == 503, answer.text
    [error] = [e for e in _errors(logs) if "is not served" in e]
    assert "OPAL_SCOPES_GIT_ALLOWED_HOSTS" in error, error


def test_the_policy_repo_url_is_served_whatever_the_settings(origin, monkeypatch):
    """POLICY_REPO_URL, which the operator sets, is the default scope's source
    in scopes mode: git may read it from the server's disk."""
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", str(origin))
    http = _client(_stored_with_clone("default", str(origin), origin))

    answer = http.get("/scopes/default/policy")

    assert answer.status_code == 200, answer.text
    assert [m["rego"] for m in answer.json()["policy_modules"]] == [POLICY]


def test_an_unknown_scope_is_not_served_a_default_scope_whose_source_is_refused(
    origin,
):
    http = _client(_stored_with_clone("default", str(origin), origin))

    with capture_records() as logs:
        answer = http.get("/scopes/unknown/policy")

    assert answer.status_code == 503, answer.text
    assert "from the clone" not in answer.text
    [error] = [e for e in _errors(logs) if "is not served" in e]
    assert LOCAL_SOURCES in error, error


def test_no_host_name_is_resolved_on_the_request_path(origin, monkeypatch):
    """A name whose DNS points at the server now is the sync's to refuse
    (check_stored_source): the bundle request reads the URL alone."""
    looked_up = []

    def _getaddrinfo(host, *args, **kwargs):
        looked_up.append(host)
        raise AssertionError(f"resolved {host} on the request path")

    monkeypatch.setattr(socket, "getaddrinfo", _getaddrinfo)
    http = _client(
        _stored_with_clone("s", "https://git.example.test/org/policy.git", origin)
    )

    answer = http.get("/scopes/s/policy")

    assert answer.status_code == 200, answer.text
    assert looked_up == []
