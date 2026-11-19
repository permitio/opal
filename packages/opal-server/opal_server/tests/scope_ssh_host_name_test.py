"""A scope source's host must be one host name: no host that ssh's known_hosts
reads as a list of hosts or a pattern.

ssh-keyscan of ``a.example,github.com`` connects to the first name that
answers and prints one line named ``a.example,github.com``, which every
known_hosts reader (libssh2 included) reads as a key for both hosts. Such a
host is refused at PUT /scopes and before every clone or fetch, whatever the
settings, and libgit2's record of host keys takes only the lines ssh-keyscan
prints for the one host it was asked for.
"""

import os
import stat
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opal_common.monitoring import metrics
from opal_common.schemas.policy_source import (
    GitPolicyScopeSource,
    NoAuthData,
    SSHAuthData,
)
from opal_common.schemas.scopes import Scope
from opal_server.config import opal_server_config
from opal_server.git_fetcher import (
    GitPolicyFetcher,
    PolicyFetcherCallbacks,
    _keyscan,
    libgit2_known_hosts,
    prepare_libgit2_ssh,
)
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
def test_a_host_known_hosts_reads_as_a_list_or_a_pattern_is_refused(url, monkeypatch):
    """Whatever the settings: with every refusal that a setting decides
    switched off, and without SCOPES_GIT_ALLOWED_HOSTS. (A few of these URLs
    do not parse as URLs either, which is the reason given for them.)"""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOWED_HOSTS", [])

    assert classify_source_url(url).kind is SourceKind.UNSUPPORTED
    assert source_url_refusal(url) is not None


@pytest.mark.parametrize("url", [_LISTS[0], _LISTS[3], _LISTS[7], _PATTERNS[0]])
def test_the_refusal_says_why(url):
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
def test_one_host_name_or_address_is_taken(url):
    """A comma or a pattern character in the user or the path is no host's."""
    assert classify_source_url(url).kind is SourceKind.REMOTE
    assert source_url_refusal(url) is None


def test_a_stored_source_with_such_a_host_is_refused_before_an_op():
    with pytest.raises(ScopeSourceRefusedError, match="known_hosts"):
        check_stored_source(_LISTS[0])


# --- PUT /scopes ---------------------------------------------------------------


class _Scopes:
    def __init__(self):
        self.scopes = {}

    async def get(self, scope_id):
        if scope_id not in self.scopes:
            raise ScopeNotFoundError(scope_id)
        return self.scopes[scope_id]

    async def all(self):
        return list(self.scopes.values())

    async def put(self, scope):
        self.scopes[scope.scope_id] = scope


class _PubSub:
    def __init__(self):
        self.published = []

    async def publish(self, topics, data=None):
        self.published.append((topics, data))


class _Authenticator:
    enabled = False

    def __call__(self):
        return {}


@pytest.mark.parametrize("url", [_LISTS[0], _LISTS[3], _PATTERNS[0]])
def test_put_refuses_such_a_host_and_stores_nothing(url, tmp_path, monkeypatch):
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    store, pubsub = _Scopes(), _PubSub()
    service = ScopesService(base_dir=tmp_path, scopes=store, pubsub_endpoint=pubsub)
    app = FastAPI()
    app.include_router(
        init_scope_router(store, _Authenticator(), pubsub, service), prefix="/scopes"
    )
    scope = Scope(
        scope_id="s1",
        policy=GitPolicyScopeSource(
            source_type="git", url=url, branch="main", auth=NoAuthData()
        ),
    )

    response = TestClient(app).put("/scopes", json=scope.model_dump())

    assert response.status_code == 422, response.text
    assert "known_hosts" in response.json()["detail"]["error"]
    assert store.scopes == {}
    assert pubsub.published == []


# --- libgit2's record of host keys ---------------------------------------------


@pytest.fixture
def fake_keyscan(tmp_path, monkeypatch):
    """An ssh-keyscan on PATH that prints ``lines`` and notes each run's
    arguments; nothing connects anywhere."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    runs = tmp_path / "keyscan-runs"
    out = tmp_path / "keyscan-out"
    script = bin_dir / "ssh-keyscan"
    script.write_text(f'#!/bin/sh\necho "$@" >> {runs}\ncat {out}\n')
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)

    class _Keyscan:
        def prints(self, *lines: str) -> None:
            out.write_text("".join(f"{line}\n" for line in lines))

        def runs(self):
            return runs.read_text().splitlines() if runs.exists() else []

    keyscan = _Keyscan()
    keyscan.prints()
    return keyscan


def _recorded(clones: Path) -> str:
    known_hosts = libgit2_known_hosts(clones)
    return known_hosts.read_text() if known_hosts.exists() else ""


@pytest.mark.parametrize("url", [_LISTS[0], _LISTS[3], _PATTERNS[0]])
def test_libgit2_never_scans_or_records_such_a_host(url, tmp_path, fake_keyscan):
    """Not even for POLICY_REPO_URL, which check_stored_source leaves to the
    operator."""
    fake_keyscan.prints("a.example,github.com ssh-ed25519 AAAAkeyofaexample")
    clones = tmp_path / "git_sources"

    with pytest.raises(ScopeSourceRefusedError, match="known_hosts"):
        prepare_libgit2_ssh(clones, url)

    assert fake_keyscan.runs() == []
    assert "github.com" not in _recorded(clones)


def test_only_the_lines_for_the_host_asked_for_are_recorded(tmp_path, fake_keyscan):
    fake_keyscan.prints(
        "# github.com:22 SSH-2.0-OpenSSH_10.2",
        "github.com,gitlab.com ssh-ed25519 AAAAlistline",
        "gitlab.com ssh-ed25519 AAAAotherhost",
        "[github.com]:2222 ssh-ed25519 AAAAotherport",
        "GitHub.com ssh-ed25519 AAAAgithub",
        "github.com ssh-rsa AAAAgithubrsa",
    )

    assert _keyscan("GitHub.com", 22) == [
        "GitHub.com ssh-ed25519 AAAAgithub",
        "GitHub.com ssh-rsa AAAAgithubrsa",
    ]


def test_on_another_port_only_the_host_and_port_asked_for_is_recorded(
    tmp_path, fake_keyscan
):
    fake_keyscan.prints(
        "github.com ssh-ed25519 AAAAport22",
        "[github.com,gitlab.com]:2222 ssh-ed25519 AAAAlistline",
        "[github.com]:2222 ssh-ed25519 AAAAgithub",
    )

    assert _keyscan("github.com", 2222) == ["[github.com]:2222 ssh-ed25519 AAAAgithub"]


class _Recorder(PolicyFetcherCallbacks):
    async def on_update(self, old_head, head):
        pass


@pytest.mark.fetch_backend("libgit2")
@pytest.mark.asyncio
async def test_a_policy_repo_url_with_such_a_host_is_not_cloned(
    tmp_path, monkeypatch, fake_keyscan
):
    """The default scope's source is not checked before its ops, but its host
    is never scanned: the clone is refused, counted with reason
    source_refused and backed off."""
    url = _LISTS[0]
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", url)
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path / "base"))
    for name in ("repos", "repos_last_fetched", "repo_locks", "source_backoff"):
        monkeypatch.setattr(GitPolicyFetcher, name, {})
    failures = []
    monkeypatch.setattr(
        metrics,
        "increment",
        lambda m, tags=None: (
            failures.append(tags) if m == "opal_server.scopes.git_op_failures" else None
        ),
    )
    fake_keyscan.prints("a.example,github.com ssh-ed25519 AAAAkeyofaexample")
    source = GitPolicyScopeSource(
        source_type="git",
        url=url,
        branch="main",
        auth=SSHAuthData(username="git", private_key="fake key a"),
    )
    base = tmp_path / "base"

    await GitPolicyFetcher(
        base, "default", source, callbacks=_Recorder()
    ).fetch_and_notify_on_changes(force_fetch=True)

    assert failures == [{"op": "clone", "reason": "source_refused"}]
    assert GitPolicyFetcher.source_id(source) in GitPolicyFetcher.source_backoff
    assert fake_keyscan.runs() == []
    assert "github.com" not in _recorded(GitPolicyFetcher.base_dir(base))
