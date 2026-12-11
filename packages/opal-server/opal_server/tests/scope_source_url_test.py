"""What a scope's policy source URL may be (scopes.source_url).

A local source (a file:// URL or a path on the server's disk) is refused
unless SCOPES_GIT_ALLOW_LOCAL_SOURCES is on; with SCOPES_GIT_ALLOWED_HOSTS
set, a source on another host is refused. PUT /scopes answers 422 for such a
source, and a stored scope with one is neither cloned nor fetched, with
either fetch backend: the sync counts the failure, backs the source off and
logs an ERROR that names the setting, and the sync pass goes on.

Before each clone and fetch a stored source's host name is looked up: a
name with no address is refused, while a lookup the resolver could not do
(it did not answer, or failed) refuses nothing (HostLookupError).

conftest turns SCOPES_GIT_ALLOW_LOCAL_SOURCES on for every test, whose git
remotes are on local disk; the tests here that check the refusal turn it off.
"""

import errno
import socket
from urllib.parse import quote

import pygit2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opal_common.monitoring import metrics
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import capture_records
from opal_server import git_fetcher
from opal_server.config import opal_server_config
from opal_server.git_cli import (
    GitCliError,
    GitCliLocalError,
    GitCliRefusedSourceError,
    cli_clone,
    cli_fetch,
    pinned_connect,
    pinned_resolve,
)
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes import source_url
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.scope_repository import ScopeNotFoundError
from opal_server.scopes.service import ScopesService
from opal_server.scopes.source_url import (
    HostLookupError,
    ScopeSourceRefusedError,
    SourceKind,
    allowed_hosts,
    check_stored_source,
    classify_source_url,
    connect_address,
    pinned_http_addresses,
    source_url_refusal,
    validate_source_url_settings,
)

REMOTE, LOCAL, UNSUPPORTED = SourceKind.REMOTE, SourceKind.LOCAL, SourceKind.UNSUPPORTED
_LOCAL_SETTING = "OPAL_SCOPES_GIT_ALLOW_LOCAL_SOURCES"
_HOSTS_SETTING = "OPAL_SCOPES_GIT_ALLOWED_HOSTS"


@pytest.fixture
def refuse_local(monkeypatch):
    """The default: local sources refused."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_SOURCES", False)


def _allow_hosts(monkeypatch, *hosts: str) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOWED_HOSTS", list(hosts))


# --- how a URL is read -----------------------------------------------------


@pytest.mark.parametrize(
    "url, kind, host",
    [
        # URLs with a scheme git fetches a remote over.
        ("https://github.com/org/repo.git", REMOTE, "github.com"),
        ("http://GitHub.com/org/repo", REMOTE, "github.com"),
        ("HTTPS://github.com/org/repo", REMOTE, "github.com"),
        ("https://user:token@github.com:8443/org/repo", REMOTE, "github.com"),
        ("https://github.com", REMOTE, "github.com"),
        ("ssh://git@github.com/org/repo.git", REMOTE, "github.com"),
        ("ssh://git@github.com:2222/org/repo.git", REMOTE, "github.com"),
        ("git+ssh://github.com/org/repo", REMOTE, "github.com"),
        ("ssh+git://github.com/org/repo", REMOTE, "github.com"),
        ("git://git.example.com/repo.git", REMOTE, "git.example.com"),
        ("ssh://10.0.0.5/repo", REMOTE, "10.0.0.5"),
        # git's scp-like [user@]host:path: a colon before any slash.
        ("git@github.com:org/repo.git", REMOTE, "github.com"),
        ("github.com:org/repo.git", REMOTE, "github.com"),
        ("host:path/with:colon", REMOTE, "host"),
        ("host:~/repo", REMOTE, "host"),
        ("a:b:c", REMOTE, "a"),
        ("host:", REMOTE, "host"),
        ("10.0.0.5:repo", REMOTE, "10.0.0.5"),
        # On Linux and macOS git reads these as scp-like, host C, not a drive.
        ("C:\\repo", REMOTE, "c"),
        ("C:/repo", REMOTE, "c"),
        ("c:repo", REMOTE, "c"),
        # IPv6, in URL and scp-like form, in its usual form.
        ("ssh://git@[::1]:2222/repo", REMOTE, "::1"),
        ("ssh://[0:0::1]/repo", REMOTE, "::1"),
        ("https://[2001:DB8::1]/repo", REMOTE, "2001:db8::1"),
        ("[::1]:repo", REMOTE, "::1"),
        ("git@[::1]:repo", REMOTE, "::1"),
        ("[fe80::1]:repo", REMOTE, "fe80::1"),
        ("[host.example.com:2222]:repo", REMOTE, "host.example.com"),
        # Local: file:// in any case, and paths.
        ("file:///srv/repo.git", LOCAL, None),
        ("FILE:///srv/repo.git", LOCAL, None),
        ("file://localhost/srv/repo.git", LOCAL, None),
        ("/srv/repo.git", LOCAL, None),
        ("relative/repo", LOCAL, None),
        ("repo", LOCAL, None),
        ("./repo", LOCAL, None),
        ("../repo", LOCAL, None),
        ("~/repo", LOCAL, None),
        # A slash before the first colon: a path that holds a colon.
        ("./a:b", LOCAL, None),
        ("/srv/a:b", LOCAL, None),
        ("dir/host:path", LOCAL, None),
        ("/srv/x://y", LOCAL, None),
    ],
)
def test_a_url_is_read_as_git_reads_it(url, kind, host):
    source = classify_source_url(url)

    assert (source.kind, source.host) == (kind, host)


@pytest.mark.parametrize(
    "url, problem",
    [
        ("", "is empty"),
        ("   ", "is empty"),
        ("https://github.com/org/repo\n", "holds a control character"),
        ("https://git\thub.com/org/repo", "holds a control character"),
        ("repo\x00:x", "holds a control character"),
        ("ext::sh -c touch% /tmp/x", "names a git remote helper"),
        ("https::https://github.com/org/repo", "names a git remote helper"),
        ("github.com::org/repo", "names a git remote helper"),
        ("ftp://example.com/repo", "has a scheme other than"),
        ("x+y://example.com/repo", "has a scheme other than"),
        (" https://github.com/org/repo", "does not start with a scheme"),
        ("+x://example.com/repo", "does not start with a scheme"),
        ("https://[::1/repo", "does not parse as a URL"),
        ("https://github.com:99999/repo", "does not parse as a URL"),
        ("https:///repo", "names no host"),
        ("ssh://:22/repo", "names no host"),
        (":repo", "names no host"),
        ("git@:repo", "names no host"),
        ("[::1]", "names no path"),
    ],
)
def test_a_url_git_would_not_fetch_as_a_remote_is_unsupported(url, problem):
    source = classify_source_url(url)

    assert source.kind is UNSUPPORTED
    assert source.problem is not None and source.problem.startswith(problem)


@pytest.mark.parametrize(
    "url",
    [
        # git finds an "@[" anywhere and reads the host from its brackets:
        # other.example, where Python reads github.com.
        "ssh://github.com/x@[other.example]/y",
        # git percent-decodes first: host github.example, path /x@other...
        "ssh://github.example%2Fx@other.example/y",
        # ... and finds the decoded "@[" in the path: host other.example.
        "ssh://github.com/x%40%5Bother.example%5D/y",
        # git reads the host part up to the first slash.
        "ssh://github.com#@other.example/x",
        "https://github.com?@other.example/x",
        "https://a@b@github.com/x",
        "https://other.example\\@github.com/x",
        "https://gïthub.com/x",
        "git://user@github.com/repo",
        "ssh://[fe80::1%25eth0]/repo",
        "a@b@github.com:repo",
        "host:p@[other.example]:y",
        "[fe80::1%eth0]:repo",
        "[other.example]x:repo",
    ],
)
def test_a_host_the_parsers_could_read_differently_is_not_given(url):
    source = classify_source_url(url)

    assert source.kind is REMOTE
    assert source.host is None


# --- the refusal, with each setting ----------------------------------------


@pytest.mark.parametrize("url", ["file:///srv/repo.git", "/srv/repo", "./repo"])
def test_a_local_source_is_refused_by_default_naming_the_setting(url, refuse_local):
    reason = source_url_refusal(url)

    assert reason is not None and _LOCAL_SETTING in reason


@pytest.mark.parametrize("url", ["file:///srv/repo.git", "/srv/repo", "./repo"])
def test_a_local_source_is_taken_with_the_setting_on(url):
    assert opal_server_config.SCOPES_GIT_ALLOW_LOCAL_SOURCES
    assert source_url_refusal(url) is None


def test_the_setting_is_off_by_default():
    """The declared default, not the conftest's: an environment that sets it is
    not what this reads."""
    entry = opal_server_config.entries["SCOPES_GIT_ALLOW_LOCAL_SOURCES"]

    assert entry.default is False


@pytest.mark.parametrize("url", ["ext::sh -c x", "ftp://example.com/r", ""])
def test_an_unsupported_url_is_refused_whatever_the_settings(url):
    assert source_url_refusal(url) is not None


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/org/repo",
        "git@gitlab.example.com:org/repo.git",
        "ssh://github.com/x@[other.example]/y",
    ],
)
def test_any_remote_host_is_taken_without_an_allowlist(url, refuse_local):
    assert allowed_hosts() is None
    assert source_url_refusal(url) is None


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/org/repo",
        "https://GITHUB.COM/org/repo",
        "https://x-access-token:t@github.com:443/org/repo",
        "ssh://git@github.com:2222/org/repo",
        "git@github.com:org/repo.git",
        "git://github.com/org/repo",
    ],
)
def test_a_host_on_the_allowlist_is_taken_whatever_its_case_port_and_user(
    url, refuse_local, monkeypatch
):
    _allow_hosts(monkeypatch, "GitHub.com")

    assert source_url_refusal(url) is None


@pytest.mark.parametrize(
    "url",
    [
        "https://gitlab.com/org/repo",
        "https://github.com.other.example/org/repo",
        "https://github.com./org/repo",
        "https://sub.github.com/org/repo",
        "git@gitlab.com:org/repo.git",
        "github.com.other.example:org/repo",
    ],
)
def test_a_host_off_the_allowlist_is_refused_naming_the_setting(
    url, refuse_local, monkeypatch
):
    """Exact names: no suffix, subdomain or trailing-dot match."""
    _allow_hosts(monkeypatch, "github.com")

    reason = source_url_refusal(url)

    assert reason is not None and _HOSTS_SETTING in reason
    assert "github" not in reason


@pytest.mark.parametrize(
    "url",
    [
        "ssh://github.com/x@[other.example]/y",
        "ssh://github.com/x%40%5Bother.example%5D/y",
        "ssh://github.com%2Fx@other.example/y",
        "ssh://github.com#@other.example/x",
        "https://a@b@github.com/x",
        "host:p@[github.com]:y",
    ],
)
def test_a_host_that_could_be_read_two_ways_is_refused_with_an_allowlist(
    url, refuse_local, monkeypatch
):
    _allow_hosts(monkeypatch, "github.com", "other.example", "host")

    reason = source_url_refusal(url)

    assert reason is not None and _HOSTS_SETTING in reason


@pytest.mark.parametrize(
    "entry, url",
    [
        ("::1", "ssh://git@[::1]:2222/repo"),
        ("[::1]", "[::1]:repo"),
        ("0:0:0:0:0:0:0:1", "git@[::1]:repo"),
        ("2001:db8::1", "https://[2001:DB8:0::1]/repo"),
        ("10.0.0.5", "10.0.0.5:repo"),
        ("10.0.0.5", "https://10.0.0.5:8443/repo"),
    ],
)
def test_ip_addresses_match_in_their_usual_form(entry, url, refuse_local, monkeypatch):
    _allow_hosts(monkeypatch, entry)

    assert source_url_refusal(url) is None


def test_a_local_source_is_decided_by_its_own_setting_alone(monkeypatch):
    """A local source has no host: with the allowlist set it is taken when
    local sources are, and refused, naming the local setting, when not."""
    _allow_hosts(monkeypatch, "github.com")
    assert source_url_refusal("file:///srv/repo.git") is None

    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_SOURCES", False)
    reason = source_url_refusal("file:///srv/repo.git")
    assert reason is not None and _LOCAL_SETTING in reason


def test_an_allowlist_of_entries_that_are_not_hosts_refuses_every_host(
    refuse_local, monkeypatch
):
    """Fails closed: a set list matches only what its valid entries name."""
    _allow_hosts(monkeypatch, "https://github.com", "github.com:22")

    assert allowed_hosts() == frozenset()
    assert source_url_refusal("https://github.com/org/repo") is not None


@pytest.mark.parametrize(
    "entry", ["https://github.com", "github.com:22", "git@github.com", "", "a/b", "[x]"]
)
def test_a_scopes_server_does_not_start_with_an_entry_that_is_not_a_host(
    entry, monkeypatch
):
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    _allow_hosts(monkeypatch, "github.com", entry)

    with pytest.raises(ValueError, match=_HOSTS_SETTING):
        validate_source_url_settings()


def test_valid_entries_start_and_are_not_checked_outside_scopes_mode(monkeypatch):
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    _allow_hosts(monkeypatch, "github.com", " GitLab.example.com ", "::1", "[::2]")
    validate_source_url_settings()
    assert allowed_hosts() == {"github.com", "gitlab.example.com", "::1", "::2"}

    monkeypatch.setattr(opal_server_config, "SCOPES", False)
    _allow_hosts(monkeypatch, "https://github.com")
    validate_source_url_settings()


# --- PUT /scopes -----------------------------------------------------------


class _Scopes:
    def __init__(self, scopes=()):
        self.scopes = {s.scope_id: s for s in scopes}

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


def _scope(scope_id: str, url: str, branch: str = "master") -> Scope:
    return Scope(
        scope_id=scope_id,
        policy=GitPolicyScopeSource(
            source_type="git", url=url, branch=branch, auth=NoAuthData()
        ),
    )


def _client(store: _Scopes, pubsub: _PubSub, base_dir) -> TestClient:
    service = ScopesService(base_dir=base_dir, scopes=store, pubsub_endpoint=pubsub)
    app = FastAPI()
    app.include_router(
        init_scope_router(store, _Authenticator(), pubsub, service), prefix="/scopes"
    )
    return TestClient(app)


@pytest.mark.parametrize("url", ["file:///srv/repo.git", "/srv/repo.git", "repo"])
def test_put_refuses_a_local_source_and_stores_nothing(
    url, tmp_path, monkeypatch, refuse_local
):
    """For a new scope and for an update of a stored one."""
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    stored = _scope("s-stored", "https://git.example.com/org/policy.git")
    store, pubsub = _Scopes([stored]), _PubSub()
    client = _client(store, pubsub, tmp_path)

    for scope_id in ("s-new", "s-stored"):
        response = client.put("/scopes", json=_scope(scope_id, url).model_dump())

        assert response.status_code == 422, response.text
        error = response.json()["detail"]["error"]
        assert error.startswith("policy.url is a file:// URL or a path")
        assert f"{_LOCAL_SETTING}=true" in error
    assert store.scopes == {"s-stored": stored}
    assert pubsub.published == []


def test_put_takes_a_local_source_with_the_setting_on(tmp_path, monkeypatch):
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    store = _Scopes()
    scope = _scope("s1", "file:///srv/repo.git")

    response = _client(store, _PubSub(), tmp_path).put(
        "/scopes", json=scope.model_dump()
    )

    assert response.status_code == 201, response.text
    assert store.scopes == {"s1": scope}


def test_put_refuses_an_unsupported_url(tmp_path, monkeypatch):
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    store = _Scopes()

    response = _client(store, _PubSub(), tmp_path).put(
        "/scopes", json=_scope("s1", "ext::sh -c x").model_dump()
    )

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["error"].startswith(
        "policy.url names a git remote helper"
    )
    assert store.scopes == {}


def test_put_checks_the_allowlist_and_never_echoes_the_url(
    tmp_path, monkeypatch, refuse_local
):
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    _allow_hosts(monkeypatch, "github.com")
    store = _Scopes()
    client = _client(store, _PubSub(), tmp_path)
    refused = _scope("s1", "https://user:s3cr3t-token@gitlab.example/org/repo")
    taken = _scope("s2", "https://user:s3cr3t-token@github.com/org/repo")

    response = client.put("/scopes", json=refused.model_dump())
    assert response.status_code == 422, response.text
    assert response.json() == {
        "detail": {
            "error": f"policy.url names a host that is not in the server's "
            f"{_HOSTS_SETTING}"
        }
    }
    assert "s3cr3t" not in response.text and "gitlab" not in response.text

    response = client.put("/scopes", json=taken.model_dump())
    assert response.status_code == 201, response.text
    assert store.scopes == {"s2": taken}


# --- a stored scope, at fetch time -----------------------------------------


@pytest.fixture
def fetcher_state(monkeypatch):
    """No fetcher state from another test, and none left for the next."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_REPACK_PACK_LIMIT", 0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_BACKOFF_BASE_SECONDS", 60.0)
    monkeypatch.setattr(git_fetcher, "_repacks_due", {})
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()
    yield
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()


@pytest.fixture
def failures(monkeypatch):
    """The opal_server.scopes.git_op_failures counted, by their tags."""
    counted = []
    increment = metrics.increment

    def _increment(metric, tags=None):
        if metric == "opal_server.scopes.git_op_failures":
            counted.append(tags)
        return increment(metric, tags=tags)

    monkeypatch.setattr(metrics, "increment", _increment)
    return counted


@pytest.fixture
def git_ops(monkeypatch):
    """Every git op the fetcher starts, by where it runs (git_cli, or the git
    executor the repack runs on); each still runs."""
    started = []

    def _recording(name, run):
        async def _run(*args, **kwargs):
            started.append(name)
            return await run(*args, **kwargs)

        return _run

    monkeypatch.setattr(
        git_fetcher,
        "run_in_git_executor",
        _recording("executor", git_fetcher.run_in_git_executor),
    )
    monkeypatch.setattr(
        git_fetcher, "run_git_cli_op", _recording("cli", git_fetcher.run_git_cli_op)
    )
    return started


def _clone_path(base_dir, scope: Scope):
    return GitPolicyFetcher.repo_clone_path(base_dir, scope.policy)


def _origin_head(clone_path) -> str:
    repo = pygit2.Repository(str(clone_path))
    try:
        return str(repo.lookup_reference("refs/remotes/origin/master").target)
    finally:
        repo.free()


def _errors(logs):
    return [r["message"] for r in logs.emitted if r["level"].name == "ERROR"]


@pytest.mark.asyncio
async def test_a_stored_local_source_is_not_cloned(
    git_origin, tmp_path, monkeypatch, fetcher_state, failures, git_ops
):
    """Refused before any git op: no clone, the failure counted and backed
    off, and an ERROR that names the setting."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_SOURCES", False)
    scope = _scope("s1", git_origin.url)
    base_dir = tmp_path / "opal"
    svc = ScopesService(
        base_dir=base_dir, scopes=_Scopes([scope]), pubsub_endpoint=_PubSub()
    )

    with capture_records() as logs:
        await svc.sync_scope(scope_id="s1")

    assert git_ops == []
    assert not _clone_path(base_dir, scope).exists()
    assert failures == [{"op": "clone", "reason": "source_refused"}]
    source_id = GitPolicyFetcher.source_id(scope.policy)
    assert source_id in GitPolicyFetcher.source_backoff
    assert GitPolicyFetcher.source_backoff[source_id].consecutive_failures == 1
    [error] = _errors(logs)
    assert error.startswith(f"Could not clone {git_origin.url} for scope s1: ")
    assert f"{_LOCAL_SETTING}=true" in error


@pytest.mark.asyncio
async def test_a_stored_local_source_cloned_before_is_not_fetched(
    git_origin, tmp_path, monkeypatch, fetcher_state, failures, git_ops
):
    """A clone made while local sources were allowed stays as it was."""
    scope = _scope("s1", git_origin.url)
    base_dir = tmp_path / "opal"
    svc = ScopesService(
        base_dir=base_dir, scopes=_Scopes([scope]), pubsub_endpoint=_PubSub()
    )
    await svc.sync_scope(scope_id="s1")
    cloned = _origin_head(_clone_path(base_dir, scope))
    git_origin.commit("master")
    git_ops.clear()
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_SOURCES", False)

    with capture_records() as logs:
        await svc.sync_scope(scope_id="s1", force_fetch=True)

    assert git_ops == []
    assert _origin_head(_clone_path(base_dir, scope)) == cloned
    assert failures == [{"op": "fetch", "reason": "source_refused"}]
    [error] = _errors(logs)
    assert error.startswith(f"Could not fetch {git_origin.url} for scope s1: ")
    assert f"{_LOCAL_SETTING}=true" in error


@pytest.mark.asyncio
async def test_a_refused_scope_does_not_stop_the_sync_pass(
    git_origin, git_http, make_origin, tmp_path, monkeypatch, fetcher_state, failures
):
    """The pass syncs the other scopes; the refused one is backed off, and the
    pass's next attempt skips it."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_SOURCES", False)
    make_origin(git_http.root / "repo.git")
    refused, served = (
        _scope("s-local", git_origin.url),
        _scope("s-http", git_http.url("repo.git")),
    )
    base_dir = tmp_path / "opal"
    svc = ScopesService(
        base_dir=base_dir,
        scopes=_Scopes([refused, served]),
        pubsub_endpoint=_PubSub(),
    )

    await svc.sync_scopes(run_due_repacks=False)
    await svc.sync_scopes(run_due_repacks=False)

    assert _clone_path(base_dir, served).exists()
    assert not _clone_path(base_dir, refused).exists()
    assert failures == [{"op": "clone", "reason": "source_refused"}]


@pytest.mark.asyncio
async def test_a_stored_source_off_the_allowlist_is_not_cloned(
    git_http, make_origin, tmp_path, monkeypatch, fetcher_state, failures, git_ops
):
    make_origin(git_http.root / "repo.git")
    scope = _scope("s1", git_http.url("repo.git"))
    base_dir = tmp_path / "opal"
    svc = ScopesService(
        base_dir=base_dir, scopes=_Scopes([scope]), pubsub_endpoint=_PubSub()
    )
    _allow_hosts(monkeypatch, "git.example.com")

    with capture_records() as logs:
        await svc.sync_scope(scope_id="s1")

    assert git_ops == [] and git_http.requests == []
    assert failures == [{"op": "clone", "reason": "source_refused"}]
    [error] = _errors(logs)
    assert _HOSTS_SETTING in error

    _allow_hosts(monkeypatch, "git.example.com", "127.0.0.1")
    GitPolicyFetcher.source_backoff.clear()
    await svc.sync_scope(scope_id="s1")

    assert _clone_path(base_dir, scope).exists()


@pytest.mark.asyncio
async def test_the_policy_repo_url_of_the_default_scope_is_not_checked(
    git_origin, tmp_path, monkeypatch, fetcher_state, failures
):
    """OPAL_POLICY_REPO_URL is the operator's, and scopes mode stores it as the
    default scope."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_SOURCES", False)
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", git_origin.url)
    scope = _scope("default", git_origin.url)
    base_dir = tmp_path / "opal"
    svc = ScopesService(
        base_dir=base_dir, scopes=_Scopes([scope]), pubsub_endpoint=_PubSub()
    )

    await svc.sync_scope(scope_id="default")

    assert _clone_path(base_dir, scope).exists()
    assert failures == []


# --- the git command line's transports and redirects ------------------------


@pytest.mark.asyncio
async def test_git_may_read_the_policy_repo_url_from_disk(
    git_origin, tmp_path, monkeypatch, refuse_local
):
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", git_origin.url)
    source = _source(git_origin.url)

    await cli_clone(
        git_origin.url, tmp_path / "clone", source, remote="origin", timeout=60
    )

    assert (tmp_path / "clone" / ".git").is_dir()


@pytest.mark.parametrize("form", ["file-url", "path"])
@pytest.mark.asyncio
async def test_git_refuses_a_local_clone_with_local_sources_refused(
    form, git_origin, tmp_path, refuse_local
):
    """Below the fetcher's own check: git itself is not allowed the file
    transport."""
    url = git_origin.url if form == "file-url" else str(git_origin.path)
    with pytest.raises(GitCliError, match="transport 'file' not allowed"):
        await cli_clone(
            url, tmp_path / "clone", _source(url), remote="origin", timeout=60
        )

    assert not (tmp_path / "clone").exists()


def _redirecting(git_http, make_git_http, make_origin, tmp_path, target_host):
    """git_http redirecting every request to another server, on
    ``target_host``, that serves repo.git; that server."""
    other = make_git_http(tmp_path / "other")
    make_origin(other.root / "repo.git")
    git_http.redirect_to = f"http://{target_host}:{other.server_address[1]}"
    return other


def _source(url: str) -> GitPolicyScopeSource:
    return GitPolicyScopeSource(
        source_type="git", url=url, branch="master", auth=NoAuthData()
    )


@pytest.mark.parametrize("target_host", ["localhost", "127.0.0.1"])
@pytest.mark.asyncio
async def test_with_an_allowlist_git_follows_no_redirect(
    target_host, git_http, make_git_http, make_origin, tmp_path, monkeypatch
):
    """To another host, or to another port on the same one."""
    other = _redirecting(git_http, make_git_http, make_origin, tmp_path, target_host)
    _allow_hosts(monkeypatch, "127.0.0.1", "localhost")
    url = git_http.url("repo.git")

    with pytest.raises(GitCliError):
        await cli_clone(
            url, tmp_path / "cli", _source(url), remote="origin", timeout=60
        )

    assert git_http.requests and not other.requests


@pytest.mark.asyncio
async def test_without_an_allowlist_git_follows_a_redirect(
    git_http, make_git_http, make_origin, tmp_path
):
    other = _redirecting(git_http, make_git_http, make_origin, tmp_path, "localhost")
    url = git_http.url("repo.git")

    await cli_clone(url, tmp_path / "cli", _source(url), remote="origin", timeout=60)

    assert other.requests


@pytest.mark.asyncio
async def test_with_an_allowlist_a_git_fetch_follows_no_redirect(
    git_http, make_git_http, make_origin, tmp_path, monkeypatch
):
    """The fetch of a clone made before, as well as a clone."""
    make_origin(git_http.root / "repo.git")
    url = git_http.url("repo.git")
    await cli_clone(url, tmp_path / "cli", _source(url), remote="origin", timeout=60)
    other = _redirecting(git_http, make_git_http, make_origin, tmp_path, "localhost")
    _allow_hosts(monkeypatch, "127.0.0.1", "localhost")

    with pytest.raises(GitCliError):
        await cli_fetch(
            tmp_path / "cli", "origin", _source(url), prune=False, timeout=60
        )

    assert not other.requests


# --- a host or a user that reads as an option --------------------------------------

_OPTION_LIKE = [
    "ssh://-oProxyCommand=x/repo.git",
    "ssh://-oProxyCommand=x@git.example.com/repo.git",
    "ssh://%2DoProxyCommand=x/repo.git",
    "ssh://%2doProxyCommand=x@git.example.com/repo.git",
    "git+ssh://-h.example.com/repo.git",
    "https://-h.example.com/repo.git",
    "http://-user@h.example.com/repo.git",
    "git://-h.example.com/repo.git",
    "-oProxyCommand=x:repo.git",
    "-user@git.example.com:repo.git",
    "git@-oProxyCommand=x:repo.git",
    "git@[-x]:repo.git",
]


@pytest.mark.parametrize("url", _OPTION_LIKE)
def test_a_host_or_user_starting_with_a_dash_is_refused_whatever_the_settings(
    url, monkeypatch
):
    """Git refuses such a host or user for ssh (connect.c's "strange hostname"
    and "strange username"); a scope's source may not have one, with any
    scheme, as any parser reads it."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_SOURCES", True)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", True)

    assert classify_source_url(url).kind is UNSUPPORTED
    reason = source_url_refusal(url)
    assert reason is not None and "starting with -" in reason


@pytest.mark.parametrize(
    "url",
    [
        "ssh://git-user@git-host.example.com/repo.git",
        "git@git-host.example.com:org/-repo.git",
        "https://a-b.example.com/-/repo.git",
        "ssh://git@host.example.com/-repo.git",
    ],
)
def test_a_dash_inside_a_host_or_user_or_in_the_path_is_taken(url):
    assert classify_source_url(url).kind is REMOTE
    assert source_url_refusal(url) is None


def test_put_refuses_a_host_starting_with_a_dash(tmp_path, monkeypatch):
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    store, pubsub = _Scopes(), _PubSub()

    response = _client(store, pubsub, tmp_path).put(
        "/scopes",
        json=_scope("s1", "ssh://-oProxyCommand=x/repo.git").model_dump(),
    )

    assert response.status_code == 422, response.text
    assert "starting with -" in response.json()["detail"]["error"]
    assert store.scopes == {}
    assert pubsub.published == []


# --- the lookup of a stored source's host name -------------------------------------

_NAME = "repo.example.test"
# What getaddrinfo raises for a lookup it could not do: the resolver did not
# answer (EAI_AGAIN) or failed (EAI_FAIL), or a system error (EAI_SYSTEM), which
# Python raises as the OSError of its errno.
_LOOKUP_FAILURES = [
    pytest.param(
        socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution"),
        id="EAI_AGAIN",
    ),
    pytest.param(
        socket.gaierror(socket.EAI_FAIL, "Non-recoverable failure in name resolution"),
        id="EAI_FAIL",
    ),
    pytest.param(OSError(errno.EMFILE, "Too many open files"), id="EAI_SYSTEM"),
]
# What it raises for a name that has no address, and for one that cannot be
# looked up as written.
_NO_ADDRESS = [
    pytest.param(
        socket.gaierror(socket.EAI_NONAME, "Name or service not known"),
        id="EAI_NONAME",
    ),
    *(
        [
            pytest.param(
                socket.gaierror(
                    socket.EAI_NODATA, "No address associated with hostname"
                ),
                id="EAI_NODATA",
            )
        ]
        if hasattr(socket, "EAI_NODATA")
        else []
    ),
    pytest.param(UnicodeError("label too long"), id="UnicodeError"),
]


@pytest.fixture
def lookup_raises(monkeypatch):
    """Every lookup raises what the test hands this. Local addresses are
    refused, so a stored source's host name is looked up before its op."""

    def _set(error: Exception) -> None:
        def _getaddrinfo(host, port, *args, **kwargs):
            raise error

        monkeypatch.setattr(source_url.socket, "getaddrinfo", _getaddrinfo)

    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", False)
    return _set


@pytest.mark.parametrize("error", _LOOKUP_FAILURES)
@pytest.mark.parametrize(
    "url",
    [
        f"https://{_NAME}/org/r.git",
        f"ssh://git@{_NAME}/org/r.git",
        f"git@{_NAME}:org/r.git",
        f"git://{_NAME}/org/r.git",
    ],
)
def test_a_lookup_the_resolver_could_not_do_refuses_nothing(url, error, lookup_raises):
    """That says nothing of the name: the check fails with an error that names
    the resolver's error, not with a refusal of the source."""
    lookup_raises(error)

    with pytest.raises(HostLookupError) as failed:
        check_stored_source(url)

    assert failed.value.host == _NAME
    assert str(error) in str(failed.value)
    assert "could not be looked up" in str(failed.value)


@pytest.mark.parametrize("error", _LOOKUP_FAILURES)
@pytest.mark.parametrize(
    "url, addresses_of",
    [
        (f"https://{_NAME}/org/r.git", pinned_http_addresses),
        (f"ssh://git@{_NAME}/org/r.git", connect_address),
    ],
    ids=["http(s)", "ssh"],
)
def test_a_lookup_at_connect_time_the_resolver_could_not_do_refuses_nothing(
    url, addresses_of, error, lookup_raises
):
    """Without the op's check, the name is looked up for git to connect to: a
    lookup that could not be done is no refusal there either."""
    lookup_raises(error)

    with pytest.raises(HostLookupError) as failed:
        addresses_of(url)

    assert failed.value.host == _NAME


@pytest.mark.parametrize("error", _NO_ADDRESS)
@pytest.mark.parametrize(
    "url, addresses_of",
    [
        (f"https://{_NAME}/org/r.git", pinned_http_addresses),
        (f"ssh://git@{_NAME}/org/r.git", connect_address),
    ],
    ids=["http(s)", "ssh"],
)
def test_a_name_with_no_address_is_still_refused(
    url, addresses_of, error, lookup_raises
):
    """A name the resolver says has no address, or one that cannot be looked up
    as written: git would look it up again unchecked, so the source is
    refused, with or without the op's check."""
    lookup_raises(error)

    resolved = check_stored_source(url)

    assert resolved.addresses == {_NAME: None}
    for checked in (resolved, None):
        with pytest.raises(ScopeSourceRefusedError, match=f"{_NAME} does not resolve"):
            addresses_of(url, checked)


@pytest.mark.parametrize(
    "error, raised, says",
    [
        pytest.param(
            socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution"),
            GitCliLocalError,
            "could not be looked up",
            id="EAI_AGAIN",
        ),
        pytest.param(
            socket.gaierror(socket.EAI_NONAME, "Name or service not known"),
            GitCliRefusedSourceError,
            f"{_NAME} does not resolve",
            id="EAI_NONAME",
        ),
    ],
)
@pytest.mark.parametrize(
    "url, addresses_of",
    [
        (f"https://{_NAME}/org/r.git", pinned_resolve),
        (f"ssh://git@{_NAME}/org/r.git", pinned_connect),
    ],
    ids=["http(s)", "ssh"],
)
def test_git_s_command_line_refuses_only_a_name_with_no_address(
    url, addresses_of, error, raised, says, lookup_raises
):
    """Where git's command line gets the addresses to connect to: a lookup the
    resolver could not do fails the op on the server's side
    (GitCliLocalError), and only a name with no address is a refused source
    (GitCliRefusedSourceError)."""
    lookup_raises(error)

    with pytest.raises(GitCliLocalError) as failed:
        addresses_of(url)

    assert type(failed.value) is raised
    assert says in str(failed.value)


# URLs that connect to _NAME, and whose user or password, percent-decoded,
# holds an @ (or a / before one): read whole and decoded, such a URL shows a
# piece of its user info where a host would be (``piece``). Only an http(s)
# URL's host, and an ssh or git:// URL without its password, reach git.
_USER_INFO_READ_AS_A_HOST = [
    pytest.param(f"https://alice:Pa%40Abc123@{_NAME}/org/r.git", "abc123", id="https"),
    pytest.param(
        f"https://alice:Pa%40Abc%3A123@{_NAME}/org/r.git", "abc", id="https-colon"
    ),
    pytest.param(
        f"https://alice%40mail.example:tok@{_NAME}/org/r.git",
        "mail.example",
        id="https-email-user",
    ),
    pytest.param(f"https://tok%2Fen@{_NAME}/org/r.git", "tok", id="https-slash-user"),
    pytest.param(f"ssh://alice%40corp@{_NAME}/org/r.git", "corp", id="ssh-email-user"),
    pytest.param(
        f"ssh://alice:x%40secret%2Fz@{_NAME}/org/r.git", "secret", id="ssh-password"
    ),
]


class _Resolver:
    """Answers the names in ``answers``, each with 192.0.2.10; any other
    lookup fails as when the resolver does not answer (EAI_AGAIN). ``asked``:
    the names it was asked for."""

    def __init__(self, *answers: str) -> None:
        self.answers = set(answers)
        self.asked = []

    def getaddrinfo(self, host, port, *args, **kwargs):
        self.asked.append(host)
        if host not in self.answers:
            raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.10", port or 0))]


@pytest.fixture
def resolver(monkeypatch):
    """Install a _Resolver the test makes, with local addresses refused."""

    def _install(fake: _Resolver) -> _Resolver:
        monkeypatch.setattr(source_url.socket, "getaddrinfo", fake.getaddrinfo)
        return fake

    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", False)
    return _install


@pytest.mark.parametrize("url, piece", _USER_INFO_READ_AS_A_HOST)
def test_only_the_host_the_op_connects_to_is_looked_up(url, piece, resolver):
    """A piece of the user info is not sent to the resolver, and its lookup
    cannot fail the op."""
    fake = resolver(_Resolver(_NAME))

    resolved = check_stored_source(url)

    assert fake.asked == [_NAME]
    assert resolved.addresses == {_NAME: ("192.0.2.10",)}


@pytest.mark.parametrize("url, piece", _USER_INFO_READ_AS_A_HOST)
def test_a_failed_lookup_names_no_host_in_its_message(url, piece, resolver):
    """The message, which the op's log line carries, names no host: the line
    names the source's URL, redacted."""
    resolver(_Resolver())

    with pytest.raises(HostLookupError) as failed:
        check_stored_source(url)

    assert failed.value.host == _NAME
    assert piece not in str(failed.value).lower()
    assert _NAME not in str(failed.value)


@pytest.mark.parametrize("url, piece", _USER_INFO_READ_AS_A_HOST)
def test_scopes_share_a_host_whatever_their_user_info(url, piece):
    """SCOPES_GIT_HOST_SHARE counts the op for the host it connects to."""
    assert source_url.source_host(url) == _NAME


@pytest.mark.parametrize(
    "url",
    [
        f"https://alice:x%40127.0.0.1%3A1@{_NAME}/org/r.git",
        f"ssh://alice%40localhost%3A22@{_NAME}/org/r.git",
    ],
)
def test_a_local_host_read_in_the_user_info_is_still_refused_without_a_lookup(
    url, resolver
):
    """Read whole and decoded, the URL names a local host where its user info
    is: no op connects there, but the check that looks nothing up still
    takes every reading, and refuses it."""
    fake = resolver(_Resolver(_NAME))

    reason = source_url_refusal(url)

    assert reason is not None and "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES" in reason
    with pytest.raises(ScopeSourceRefusedError):
        check_stored_source(url)
    assert fake.asked == []


@pytest.mark.parametrize("scheme", ["https", "ssh", "git+ssh", "git"])
@pytest.mark.parametrize("char", list("@:/?#[]%\\ "))
def test_no_piece_of_a_password_is_looked_up_whatever_it_holds(scheme, char, resolver):
    """Each character a URL parser reads specially, percent-encoded in the
    password, twice."""
    password = quote(f"Pa{char}Abc{char}123", safe="")
    fake = resolver(_Resolver(_NAME))

    check_stored_source(f"{scheme}://alice:{password}@{_NAME}/org/r.git")

    assert fake.asked == [_NAME]
