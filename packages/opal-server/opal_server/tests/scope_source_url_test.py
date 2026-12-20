"""What a scope's policy source URL may be (scopes.source_url).

A local source (a file:// URL or a path on the server's disk) is refused
unless SCOPES_GIT_ALLOW_LOCAL_SOURCES is on; with SCOPES_GIT_ALLOWED_HOSTS
set, a source on another host is refused. PUT /scopes answers 422 for such a
source, and a stored scope with one is neither cloned nor fetched: the sync
counts the failure, backs the source off and logs an ERROR that names the
setting, and the sync pass goes on. With SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES
on and SCOPES_GIT_ALLOWED_HOSTS empty, a scopes server says at start that a
source may be on any host it can reach.

Before each clone and fetch a stored source's host name is looked up: a
name with no address is refused, while a lookup the resolver could not do
(it did not answer, or failed) refuses nothing (HostLookupError).

conftest turns SCOPES_GIT_ALLOW_LOCAL_SOURCES on for every test, whose git
remotes are on local disk; the tests here that check the refusal turn it off.
"""

import errno
import socket
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any, Never, Protocol, cast
from urllib.parse import quote

import pygit2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastapi_websocket_pubsub import PubSubEndpoint
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import CapturedRecords, capture_records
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
from opal_server.scopes.scope_repository import ScopeRepository
from opal_server.scopes.service import ScopesService
from opal_server.scopes.source_url import (
    HostLookupError,
    ResolvedHosts,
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
from opal_server.server import OpalServer
from opal_server.tests.conftest import GitHttpServer, GitOrigin
from opal_server.tests.scope_fakes import DisabledAuthenticator as _Authenticator
from opal_server.tests.scope_fakes import RecordingPubSub as _PubSub
from opal_server.tests.scope_fakes import WritableScopeStore as _Scopes

type _AddressInfo = list[tuple[socket.AddressFamily, socket.SocketKind, int, str, tuple[str, int]]]
# The lookup_raises fixture: every lookup raises the error it is handed.
type _LookupRaises = Callable[[Exception], None]


class _AddressesOf(Protocol):
    """Where a source's addresses are read: by the server, or for git's command line."""

    def __call__(self, url: str, resolved: ResolvedHosts | None = None, /) -> object: ...


REMOTE, LOCAL, UNSUPPORTED = SourceKind.REMOTE, SourceKind.LOCAL, SourceKind.UNSUPPORTED
_LOCAL_SETTING = "OPAL_SCOPES_GIT_ALLOW_LOCAL_SOURCES"
_HOSTS_SETTING = "OPAL_SCOPES_GIT_ALLOWED_HOSTS"
# How a URL whose host git reads differently from the server is refused.
_READ_DIFFERENTLY = "writes its host in a way git reads differently from the server"


@pytest.fixture
def refuse_local(monkeypatch: pytest.MonkeyPatch) -> None:
    """The default: local sources refused."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_SOURCES", False)


def _allow_hosts(monkeypatch: pytest.MonkeyPatch, *hosts: str) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOWED_HOSTS", list(hosts))


# --- how a URL is read -----------------------------------------------------


@pytest.mark.parametrize(
    ("url", "kind", "host"),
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
def test_a_url_is_read_as_git_reads_it(url: str, kind: SourceKind, host: str | None) -> None:
    source = classify_source_url(url)

    assert (source.kind, source.host) == (kind, host)


@pytest.mark.parametrize(
    ("url", "problem"),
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
def test_a_url_git_would_not_fetch_as_a_remote_is_unsupported(url: str, problem: str) -> None:
    source = classify_source_url(url)

    assert source.kind is UNSUPPORTED
    assert source.problem is not None
    assert source.problem.startswith(problem)


@pytest.mark.parametrize(
    ("url", "kind"),
    [
        # git finds an "@[" anywhere and reads the host from its brackets:
        # other.example, where Python reads github.com. Over ssh:// git
        # connects to that host, so the URL is refused whatever the settings.
        ("ssh://github.com/x@[other.example]/y", UNSUPPORTED),
        # git percent-decodes first: host github.example, path /x@other...
        ("ssh://github.example%2Fx@other.example/y", UNSUPPORTED),
        # ... and finds the decoded "@[" in the path: host other.example.
        ("ssh://github.com/x%40%5Bother.example%5D/y", UNSUPPORTED),
        # git reads the host part up to the first slash.
        ("ssh://github.com#@other.example/x", UNSUPPORTED),
        ("https://github.com?@other.example/x", REMOTE),
        ("https://a@b@github.com/x", REMOTE),
        ("https://other.example\\@github.com/x", REMOTE),
        ("git://user@github.com/repo", REMOTE),
        ("ssh://[fe80::1%25eth0]/repo", REMOTE),
        ("a@b@github.com:repo", REMOTE),
        ("host:p@[other.example]:y", REMOTE),
        ("[fe80::1%eth0]:repo", REMOTE),
        ("[other.example]x:repo", REMOTE),
    ],
)
def test_a_host_the_parsers_could_read_differently_is_not_given(url: str, kind: SourceKind) -> None:
    """A URL whose host the parsers could read differently is given no host.

    An ssh:// or git:// URL git reads another host of than the server is
    refused (see test_a_host_git_reads_differently_is_refused_whatever_the_settings).
    """
    source = classify_source_url(url)

    assert source.kind is kind
    assert source.host is None
    if kind is UNSUPPORTED:
        assert source.problem is not None
        assert _READ_DIFFERENTLY in source.problem


# --- the refusal, with each setting ----------------------------------------


@pytest.mark.parametrize("url", ["file:///srv/repo.git", "/srv/repo", "./repo"])
@pytest.mark.usefixtures("refuse_local")
def test_a_local_source_is_refused_by_default_naming_the_setting(url: str) -> None:
    reason = source_url_refusal(url)

    assert reason is not None
    assert _LOCAL_SETTING in reason


@pytest.mark.parametrize("url", ["file:///srv/repo.git", "/srv/repo", "./repo"])
def test_a_local_source_is_taken_with_the_setting_on(url: str) -> None:
    assert opal_server_config.SCOPES_GIT_ALLOW_LOCAL_SOURCES
    assert source_url_refusal(url) is None


def test_the_setting_is_off_by_default() -> None:
    """The declared default, not the conftest's.

    The declared default, not the conftest's: an environment that sets it is not what this reads.
    """
    entry = opal_server_config.entries["SCOPES_GIT_ALLOW_LOCAL_SOURCES"]

    assert entry.default is False


@pytest.mark.parametrize(
    ("url", "refused"),
    [
        ("https://github.com/org/repo", None),
        ("git@gitlab.example.com:org/repo.git", None),
        ("https://github.com?@other.example/x", None),
        # git connects to other.example, the server to github.com.
        ("ssh://github.com/x@[other.example]/y", _READ_DIFFERENTLY),
    ],
)
@pytest.mark.usefixtures("refuse_local")
def test_any_remote_host_is_taken_without_an_allowlist(url: str, refused: str | None) -> None:
    """Any remote host is taken without an allowlist.

    Also one the URL parsers read differently, unless git connects to
    another host than the server's, which no setting allows.
    """
    assert allowed_hosts() is None
    reason = source_url_refusal(url)

    if refused is None:
        assert reason is None
    else:
        assert reason is not None
        assert refused in reason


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
@pytest.mark.usefixtures("refuse_local")
def test_a_host_on_the_allowlist_is_taken_whatever_its_case_port_and_user(
    url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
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
@pytest.mark.usefixtures("refuse_local")
def test_a_host_off_the_allowlist_is_refused_naming_the_setting(
    url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact names: no suffix, subdomain or trailing-dot match."""
    _allow_hosts(monkeypatch, "github.com")

    reason = source_url_refusal(url)

    assert reason is not None
    assert _HOSTS_SETTING in reason
    assert "github" not in reason


@pytest.mark.parametrize(
    ("url", "says"),
    [
        # git connects to another host than the server: refused by its form,
        # before the allowlist is read.
        ("ssh://github.com/x@[other.example]/y", _READ_DIFFERENTLY),
        ("ssh://github.com/x%40%5Bother.example%5D/y", _READ_DIFFERENTLY),
        ("ssh://github.com%2Fx@other.example/y", _READ_DIFFERENTLY),
        ("ssh://github.com#@other.example/x", _READ_DIFFERENTLY),
        ("https://a@b@github.com/x", _HOSTS_SETTING),
        ("host:p@[github.com]:y", _HOSTS_SETTING),
    ],
)
@pytest.mark.usefixtures("refuse_local")
def test_a_host_that_could_be_read_two_ways_is_refused_with_an_allowlist(
    url: str, says: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _allow_hosts(monkeypatch, "github.com", "other.example", "host")

    reason = source_url_refusal(url)

    assert reason is not None
    assert says in reason


@pytest.mark.parametrize(
    ("entry", "url"),
    [
        ("::1", "ssh://git@[::1]:2222/repo"),
        ("[::1]", "[::1]:repo"),
        ("0:0:0:0:0:0:0:1", "git@[::1]:repo"),
        ("2001:db8::1", "https://[2001:DB8:0::1]/repo"),
        ("10.0.0.5", "10.0.0.5:repo"),
        ("10.0.0.5", "https://10.0.0.5:8443/repo"),
    ],
)
@pytest.mark.usefixtures("refuse_local")
def test_ip_addresses_match_in_their_usual_form(
    entry: str, url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _allow_hosts(monkeypatch, entry)

    assert source_url_refusal(url) is None


def test_a_local_source_is_decided_by_its_own_setting_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A local source is decided by SCOPES_GIT_ALLOW_LOCAL_SOURCES alone.

    A local source has no host: with the allowlist set it is taken when
    local sources are, and refused, naming the local setting, when not.
    """
    _allow_hosts(monkeypatch, "github.com")
    assert source_url_refusal("file:///srv/repo.git") is None

    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_SOURCES", False)
    reason = source_url_refusal("file:///srv/repo.git")
    assert reason is not None
    assert _LOCAL_SETTING in reason


@pytest.mark.usefixtures("refuse_local")
def test_an_allowlist_of_entries_that_are_not_hosts_refuses_every_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails closed: a set list matches only what its valid entries name."""
    _allow_hosts(monkeypatch, "https://github.com", "github.com:22")

    assert allowed_hosts() == frozenset()
    assert source_url_refusal("https://github.com/org/repo") is not None


@pytest.mark.parametrize(
    "entry", ["https://github.com", "github.com:22", "git@github.com", "", "a/b", "[x]"]
)
def test_a_scopes_server_does_not_start_with_an_entry_that_is_not_a_host(
    entry: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    _allow_hosts(monkeypatch, "github.com", entry)

    with pytest.raises(ValueError, match=_HOSTS_SETTING):
        validate_source_url_settings()


def test_valid_entries_start_and_are_not_checked_outside_scopes_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    _allow_hosts(monkeypatch, "github.com", " GitLab.example.com ", "::1", "[::2]")
    validate_source_url_settings()
    assert allowed_hosts() == {"github.com", "gitlab.example.com", "::1", "::2"}

    monkeypatch.setattr(opal_server_config, "SCOPES", False)
    _allow_hosts(monkeypatch, "https://github.com")
    validate_source_url_settings()


# --- PUT /scopes -----------------------------------------------------------


def _scope(scope_id: str, url: str, branch: str = "master") -> Scope:
    return Scope(
        scope_id=scope_id,
        policy=GitPolicyScopeSource(source_type="git", url=url, branch=branch, auth=NoAuthData()),
    )


def _service(base_dir: Path, store: _Scopes, pubsub: _PubSub) -> ScopesService:
    return ScopesService(
        base_dir=base_dir,
        scopes=cast(ScopeRepository, store),
        pubsub_endpoint=cast(PubSubEndpoint, pubsub),
    )


def _client(store: _Scopes, pubsub: _PubSub, base_dir: Path) -> TestClient:
    service = _service(base_dir, store, pubsub)
    app = FastAPI()
    app.include_router(
        init_scope_router(
            cast(ScopeRepository, store),
            cast(JWTAuthenticator, _Authenticator()),
            cast(PubSubEndpoint, pubsub),
            service,
        ),
        prefix="/scopes",
    )
    return TestClient(app)


@pytest.mark.parametrize("url", ["file:///srv/repo.git", "/srv/repo.git", "repo"])
@pytest.mark.usefixtures("refuse_local")
def test_put_refuses_a_local_source_and_stores_nothing(
    url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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


def test_put_takes_a_local_source_with_the_setting_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    store = _Scopes()
    scope = _scope("s1", "file:///srv/repo.git")

    response = _client(store, _PubSub(), tmp_path).put("/scopes", json=scope.model_dump())

    assert response.status_code == 201, response.text
    assert store.scopes == {"s1": scope}


def test_put_refuses_an_unsupported_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    store = _Scopes()

    response = _client(store, _PubSub(), tmp_path).put(
        "/scopes", json=_scope("s1", "ext::sh -c x").model_dump()
    )

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["error"].startswith("policy.url names a git remote helper")
    assert store.scopes == {}


@pytest.mark.usefixtures("refuse_local")
def test_put_checks_the_allowlist_and_never_echoes_the_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    _allow_hosts(monkeypatch, "github.com")
    store = _Scopes()
    client = _client(store, _PubSub(), tmp_path)
    refused = _scope("s1", "https://user:s3cr3t-token@gitlab.example/org/repo")
    taken = _scope("s2", "https://user:s3cr3t-token@github.com/org/repo")

    response = client.put("/scopes", json=refused.model_dump())
    assert response.status_code == 422, response.text
    assert response.json() == {
        "detail": {"error": f"policy.url names a host that is not in the server's {_HOSTS_SETTING}"}
    }
    assert "s3cr3t" not in response.text
    assert "gitlab" not in response.text

    response = client.put("/scopes", json=taken.model_dump())
    assert response.status_code == 201, response.text
    assert store.scopes == {"s2": taken}


# --- a stored scope, at fetch time -----------------------------------------


@pytest.fixture
def fetcher_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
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
def git_ops(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every git op the fetcher starts, by where it runs; each still runs.

    Every git op the fetcher starts, by where it runs (git_cli, or the git
    executor the repack runs on); each still runs.
    """
    started: list[str] = []

    def _recording[T](name: str, run: Callable[..., Awaitable[T]]) -> Callable[..., Awaitable[T]]:
        async def _run(*args: Any, **kwargs: Any) -> T:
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


def _clone_path(base_dir: Path, scope: Scope) -> Path:
    return GitPolicyFetcher.repo_clone_path(base_dir, scope.policy)


def _origin_head(clone_path: Path) -> str:
    repo = pygit2.Repository(str(clone_path))
    try:
        return str(repo.lookup_reference("refs/remotes/origin/master").target)
    finally:
        repo.free()


def _errors(logs: CapturedRecords) -> list[str]:
    return [r["message"] for r in logs.emitted if r["level"].name == "ERROR"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("fetcher_state")
async def test_a_stored_local_source_is_not_cloned(
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failures: list[dict[str, str] | None],
    git_ops: list[str],
) -> None:
    """A stored local source is refused before any git op.

    Refused before any git op: no clone, the failure counted and backed
    off, and an ERROR that names the setting.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_SOURCES", False)
    scope = _scope("s1", git_origin.url)
    base_dir = tmp_path / "opal"
    svc = _service(base_dir, _Scopes([scope]), _PubSub())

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
@pytest.mark.usefixtures("fetcher_state")
async def test_a_stored_local_source_cloned_before_is_not_fetched(
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failures: list[dict[str, str] | None],
    git_ops: list[str],
) -> None:
    """A clone made while local sources were allowed stays as it was."""
    scope = _scope("s1", git_origin.url)
    base_dir = tmp_path / "opal"
    svc = _service(base_dir, _Scopes([scope]), _PubSub())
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
@pytest.mark.usefixtures("fetcher_state")
async def test_a_refused_scope_does_not_stop_the_sync_pass(
    *,
    git_origin: GitOrigin,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failures: list[dict[str, str] | None],
) -> None:
    """A refused scope does not stop the sync pass.

    The pass syncs the other scopes; the refused one is backed off, and the
    pass's next attempt skips it.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_SOURCES", False)
    make_origin(git_http.root / "repo.git")
    refused, served = (
        _scope("s-local", git_origin.url),
        _scope("s-http", git_http.url("repo.git")),
    )
    base_dir = tmp_path / "opal"
    svc = _service(base_dir, _Scopes([refused, served]), _PubSub())

    await svc.sync_scopes(run_due_repacks=False)
    await svc.sync_scopes(run_due_repacks=False)

    assert _clone_path(base_dir, served).exists()
    assert not _clone_path(base_dir, refused).exists()
    assert failures == [{"op": "clone", "reason": "source_refused"}]


@pytest.mark.asyncio
@pytest.mark.usefixtures("fetcher_state")
async def test_a_stored_source_off_the_allowlist_is_not_cloned(
    *,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failures: list[dict[str, str] | None],
    git_ops: list[str],
) -> None:
    make_origin(git_http.root / "repo.git")
    scope = _scope("s1", git_http.url("repo.git"))
    base_dir = tmp_path / "opal"
    svc = _service(base_dir, _Scopes([scope]), _PubSub())
    _allow_hosts(monkeypatch, "git.example.com")

    with capture_records() as logs:
        await svc.sync_scope(scope_id="s1")

    assert git_ops == []
    assert git_http.requests == []
    assert failures == [{"op": "clone", "reason": "source_refused"}]
    [error] = _errors(logs)
    assert _HOSTS_SETTING in error

    _allow_hosts(monkeypatch, "git.example.com", "127.0.0.1")
    GitPolicyFetcher.source_backoff.clear()
    await svc.sync_scope(scope_id="s1")

    assert _clone_path(base_dir, scope).exists()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fetcher_state")
async def test_the_policy_repo_url_of_the_default_scope_is_not_checked(
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failures: list[dict[str, str] | None],
) -> None:
    """OPAL_POLICY_REPO_URL is the operator's, and scopes mode stores it as the default scope."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_SOURCES", False)
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", git_origin.url)
    scope = _scope("default", git_origin.url)
    base_dir = tmp_path / "opal"
    svc = _service(base_dir, _Scopes([scope]), _PubSub())

    await svc.sync_scope(scope_id="default")

    assert _clone_path(base_dir, scope).exists()
    assert failures == []


@pytest.mark.parametrize("policy_repo_url", [None, ""], ids=["unset", "empty"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("fetcher_state")
async def test_a_default_scope_stored_with_an_empty_url_is_refused(
    *,
    policy_repo_url: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failures: list[dict[str, str] | None],
    git_ops: list[str],
) -> None:
    """An earlier release stored one when OPAL_POLICY_REPO_URL was empty.

    An empty OPAL_POLICY_REPO_URL is an unset one, so this scope's source is
    checked as any other's: refused before any git op, with the reason.
    """
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", policy_repo_url)
    svc = _service(tmp_path / "opal", _Scopes([_scope("default", "")]), _PubSub())

    with capture_records() as logs:
        await svc.sync_scope(scope_id="default")

    assert git_ops == []
    assert failures == [{"op": "clone", "reason": "source_refused"}]
    [error] = _errors(logs)
    assert error.endswith("for scope default: the source's URL is empty")


# --- the git command line's transports and redirects ------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("refuse_local")
async def test_git_may_read_the_policy_repo_url_from_disk(
    git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", git_origin.url)
    source = _source(git_origin.url)

    await cli_clone(git_origin.url, tmp_path / "clone", source, remote="origin", timeout=60)

    assert (tmp_path / "clone" / ".git").is_dir()


@pytest.mark.parametrize("form", ["file-url", "path"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("refuse_local")
async def test_git_refuses_a_local_clone_with_local_sources_refused(
    form: str, git_origin: GitOrigin, tmp_path: Path
) -> None:
    """Below the fetcher's own check: git itself is not allowed the file transport."""
    url = git_origin.url if form == "file-url" else str(git_origin.path)
    with pytest.raises(GitCliError, match="transport 'file' not allowed"):
        await cli_clone(url, tmp_path / "clone", _source(url), remote="origin", timeout=60)

    assert not (tmp_path / "clone").exists()


def _redirecting(
    git_http: GitHttpServer,
    make_git_http: Callable[[Path], GitHttpServer],
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    target_host: str,
) -> GitHttpServer:
    """Redirect every request of git_http to another server that serves repo.git; return it.

    git_http redirecting every request to another server, on
    ``target_host``, that serves repo.git; that server.
    """
    other = make_git_http(tmp_path / "other")
    make_origin(other.root / "repo.git")
    git_http.redirect_to = f"http://{target_host}:{other.server_address[1]}"
    return other


def _source(url: str) -> GitPolicyScopeSource:
    return GitPolicyScopeSource(source_type="git", url=url, branch="master", auth=NoAuthData())


@pytest.mark.parametrize("target_host", ["localhost", "127.0.0.1"])
@pytest.mark.asyncio
async def test_with_an_allowlist_git_follows_no_redirect(
    *,
    target_host: str,
    git_http: GitHttpServer,
    make_git_http: Callable[[Path], GitHttpServer],
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """To another host, or to another port on the same one."""
    other = _redirecting(git_http, make_git_http, make_origin, tmp_path, target_host)
    _allow_hosts(monkeypatch, "127.0.0.1", "localhost")
    url = git_http.url("repo.git")

    with pytest.raises(GitCliError):
        await cli_clone(url, tmp_path / "cli", _source(url), remote="origin", timeout=60)

    assert git_http.requests
    assert not other.requests


@pytest.mark.asyncio
async def test_without_an_allowlist_git_follows_a_redirect(
    git_http: GitHttpServer,
    make_git_http: Callable[[Path], GitHttpServer],
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
) -> None:
    other = _redirecting(git_http, make_git_http, make_origin, tmp_path, "localhost")
    url = git_http.url("repo.git")

    await cli_clone(url, tmp_path / "cli", _source(url), remote="origin", timeout=60)

    assert other.requests


@pytest.mark.asyncio
async def test_with_an_allowlist_a_git_fetch_follows_no_redirect(
    git_http: GitHttpServer,
    make_git_http: Callable[[Path], GitHttpServer],
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fetch of a clone made before, as well as a clone."""
    make_origin(git_http.root / "repo.git")
    url = git_http.url("repo.git")
    await cli_clone(url, tmp_path / "cli", _source(url), remote="origin", timeout=60)
    other = _redirecting(git_http, make_git_http, make_origin, tmp_path, "localhost")
    _allow_hosts(monkeypatch, "127.0.0.1", "localhost")

    with pytest.raises(GitCliError):
        await cli_fetch(tmp_path / "cli", "origin", _source(url), prune=False, timeout=60)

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
    url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A host or user starting with a dash is refused whatever the settings.

    Git refuses such a host or user for ssh (connect.c's "strange hostname"
    and "strange username"); a scope's source may not have one, with any
    scheme, as any parser reads it.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_SOURCES", True)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", True)

    assert classify_source_url(url).kind is UNSUPPORTED
    reason = source_url_refusal(url)
    assert reason is not None
    assert "starting with -" in reason


@pytest.mark.parametrize(
    "url",
    [
        "ssh://git-user@git-host.example.com/repo.git",
        "git@git-host.example.com:org/-repo.git",
        "https://a-b.example.com/-/repo.git",
        "ssh://git@host.example.com/-repo.git",
    ],
)
def test_a_dash_inside_a_host_or_user_or_in_the_path_is_taken(url: str) -> None:
    assert classify_source_url(url).kind is REMOTE
    assert source_url_refusal(url) is None


def test_put_refuses_a_host_starting_with_a_dash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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


# --- a host git reads differently from the server ----------------------------------

# ssh:// and git:// URLs whose host git reads differently from Python's urlsplit:
# git percent-decodes all of such a URL before it reads the host, knows no query
# or fragment, and reads a host in brackets after the first @[.
_HOST_GIT_READS_DIFFERENTLY = [
    # A user that holds a / once decoded: git's host part ends inside it.
    "ssh://name.example%2Fx@192.0.2.10/r.git",
    "git+ssh://name.example%2Fx@192.0.2.10/r.git",
    "git://name.example%2Fx@host.example/r.git",
    "git://name.example%3A6379%2Fx@192.0.2.10/r.git",
    # A user that starts with a / once decoded: git's host part is empty.
    "ssh://%2Fx@192.0.2.10/r.git",
    # A ? or # before the @: Python's host ends there, git's does not.
    "ssh://192.0.2.10?x@name.example/r.git",
    "ssh://192.0.2.10#x@name.example/r.git",
    # An empty port, then a ? or #: Python's host ends at the :, while git cuts
    # an empty port only at the end of its host part, and keeps all of it.
    "ssh://192.0.2.10:?.name.example/r.git",
    "ssh://git@192.0.2.10:#.name.example/r.git",
    "git://192.0.2.10:?.name.example/r.git",
    # A : in the user once decoded, and a port: git looks for the port after
    # the first :, finds none, and hands ssh the host with the port.
    "ssh://user%3Aname@192.0.2.10:2222/r.git",
    # A percent-encoded character in the host, which git decodes.
    "ssh://git@ho%73t.example/r.git",
    "git://ho%73t.example/r.git",
    "ssh://git@%68ost.example/r.git",
    "ssh://git@host.example%2Fx/r.git",
    # An @[ after the host, raw or encoded: git reads the host in the brackets.
    "ssh://192.0.2.10/x@[name.example]/y",
    "ssh://192.0.2.10/x%40%5Bname.example%5D/y",
    "ssh://name.example/x@[name.example]/y",
    # The same, with an @ after the brackets: git drops what follows the closing
    # bracket, and still reads the host in the brackets.
    "ssh://192.0.2.10/x@[name.example]@/y",
    "ssh://192.0.2.10/x@[name.example]%40/y",
    "ssh://192.0.2.10/x%40%5Bname.example%5D%40/y",
    "git+ssh://192.0.2.10/x@[name.example]@/y",
    "ssh://[2001:db8::1]/x@[name.example]@/y",
    "ssh://192.0.2.10/x@[name.example:6379]@/y",
    "ssh://192.0.2.10?x@[name.example]%40/r.git",
    "ssh://192.0.2.10/x@[name.example]@192.0.2.10/r.git",
    # A user that holds a [ once decoded: the same, out of the user.
    "ssh://%5Bname.example%5D@192.0.2.10/r.git",
    "ssh://a%40%5Bname.example%5D@192.0.2.10/r.git",
    "git://%5Bname.example%5D@host.example/r.git",
    # The same once the server gives git the checked address, an IPv6 one in
    # brackets, in the host's place: git reads @[ in the user, up to the
    # address's closing bracket.
    "git://%40%5B@name.example/r.git",
    # A host in brackets that is not an IP address, which Python reads as a host
    # (an IPvFuture literal). The server gives git a git:// URL with the checked
    # address in the host's place: the brackets go with it, and git reads the
    # host out of the user. An ssh:// URL's host in brackets is an address too.
    "git://192.0.2.10%3A6379%2Fa@[v1.name.example]/r.git",
    "git://name.example%2Fa@[v1.name.example]/r.git",
    "git://[v1.name.example]/r.git",
    "git://[v1.name.example]?x/r.git",
    "ssh://git@[v1.name.example]/r.git",
    # A percent-escape in an IPv6 address's zone: Python reads all that follows
    # the % as the zone and the address before it, while git decodes the escape
    # into the address (2001:db8::1A, 2001:db8::1, or 2001:db8::1. for %2E).
    "ssh://[2001:db8::1%41]?@/r.git",
    "ssh://[2001:db8::1%41]#@/r.git",
    "ssh://[2001:db8::1%41]?%40/r.git",
    "git+ssh://[2001:db8::1%41]?@/r.git",
    "git://[2001:db8::1%41]?@/r.git",
    "git://[2001:db8::1%41]?@:9418/r.git",
    "ssh://[2001:db8::%31]?@/r.git",
    "ssh://git@[2001:db8::1%41]?@/r.git",
    "ssh://[2001:db8::1%2E]/r.git",
    "git://[2001:db8::1%2E]/r.git",
    "ssh://[2001:db8::1%41]/r.git",
    "git://[2001:db8::1%41]/r.git",
    "ssh://git@[2001:db8::1%41]:2222/r.git",
]
# ssh:// and git:// URLs that git and Python read the same host of.
_ORDINARY_SSH_AND_GIT_URLS = [
    "ssh://git@github.com/org/repo.git",
    "ssh://git@GitHub.com./org/repo.git",
    "ssh://git@github.com:2222/org/repo.git",
    "ssh://john%40example.com@gerrit.example.com:29418/project",
    "ssh://john.doe@gerrit.example.com:29418/a/b",
    "ssh://git@[2001:db8::1]:22/org/repo.git",
    "ssh://git@[2001:db8::1]/org/repo.git",
    "ssh://git@10.1.2.3/org/repo.git",
    "ssh://user:pw%2Fx@host.example/repo.git",
    "ssh://user:p%40w@host.example/repo.git",
    "ssh://host.example/repo.git",
    "git+ssh://git@host.example/repo.git",
    "ssh+git://git@host.example/repo.git",
    "git://host.example/repo.git",
    "git://host.example:9418/repo.git",
    "git://user@host.example/repo.git",
    "ssh://git@host.example/~user/repo.git",
    "ssh://git@host.example/path%20with%20space/r.git",
    "ssh://git@host.example/a?b=c",
    "ssh://git@host.example/a#frag",
    "ssh://DOMAIN%5Cuser@host.example/r.git",
    "ssh://user%3Aname@host.example/r.git",
    "ssh://git@192.0.2.10:/r.git",
    "git://192.0.2.10:/r.git",
    "ssh://[2001:db8::1]/org/repo.git",
    "git://[2001:db8::1]:9418/repo.git",
    "ssh://git@[::ffff:192.0.2.10]/r.git",
    "ssh://git@host.example/a/b@c/[d]/r.git?x#y",
    # An IPv6 address with a zone that holds no escape once git decodes it: an
    # encoded %, or a % that starts no escape, which git keeps.
    "ssh://[2001:db8::1%25eth0]/r.git",
    "ssh://git@[2001:db8::1%25eth0]:2222/r.git",
    "git://[2001:db8::1%25eth0]:9418/r.git",
    "ssh://[2001:db8::1%eth0]/r.git",
]
# An IPv6 address with a zone, which git hands ssh percent-decoded: the address
# the server reads. Link-local, so taken with local addresses allowed.
_ZONED_SSH_URL = "ssh://[fe80::1%25eth0]/repo"


@pytest.fixture
def no_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    """A host name looked up fails the test."""

    def _getaddrinfo(host: str, *_args: object, **_kwargs: object) -> Never:
        msg = f"{host} was looked up"
        raise AssertionError(msg)

    monkeypatch.setattr(source_url.socket, "getaddrinfo", _getaddrinfo)


@pytest.mark.parametrize("allow_local_addresses", [False, True])
@pytest.mark.parametrize("url", _HOST_GIT_READS_DIFFERENTLY)
@pytest.mark.usefixtures("refuse_local", "no_lookup")
def test_a_host_git_reads_differently_is_refused_whatever_the_settings(
    url: str, *, allow_local_addresses: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A host git reads differently from the server is refused whatever the settings.

    Git would connect to a host other than the one the server looks up and
    has it connect to, so no setting allows it: refused at PUT, and before
    each clone and fetch of a stored scope, before any lookup.
    """
    monkeypatch.setattr(
        opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", allow_local_addresses
    )

    source = classify_source_url(url)

    assert source.kind is UNSUPPORTED
    assert source.problem is not None
    assert source.problem.startswith(_READ_DIFFERENTLY)
    assert source_url_refusal(url) == source.problem
    with pytest.raises(ScopeSourceRefusedError, match=_READ_DIFFERENTLY):
        check_stored_source(url)


@pytest.mark.parametrize("url", _ORDINARY_SSH_AND_GIT_URLS)
def test_an_ssh_or_git_url_git_reads_as_the_server_does_is_taken(
    url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ssh:// or git:// URL git reads as the server does is taken.

    Ports, an empty port, IPv6 addresses, with a zone that still starts with
    a % once decoded, a user with an encoded @, : or backslash, a password with
    an encoded / or @, ssh's old scheme names, and a path with ?, #, @, brackets
    or an encoded space.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", False)

    assert classify_source_url(url).kind is REMOTE
    assert source_url_refusal(url) is None


def test_an_ipv6_address_with_a_zone_is_taken(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", True)

    assert classify_source_url(_ZONED_SSH_URL).kind is REMOTE
    assert source_url_refusal(_ZONED_SSH_URL) is None


@pytest.mark.parametrize(
    "url",
    [
        "https://repo%2Eexample.test/org/r.git",
        "http://ho%73t.example/r.git",
        "https://alice:pa%2Fss@repo%2Eexample.test/org/r.git",
        "git@name.example%2Fx@192.0.2.10:org/r.git",
        "name.example%2Fx@192.0.2.10:org/r.git",
    ],
)
def test_an_http_or_scp_like_url_is_not_refused_for_how_git_reads_its_host(url: str) -> None:
    """An http(s) or scp-like URL is not refused for how git reads its host.

    Git is given an http(s) URL's host alone, which curl decodes as the
    server checks it, and does not decode an scp-like URL.
    """
    assert classify_source_url(url).kind is REMOTE
    assert source_url_refusal(url) is None


@pytest.mark.parametrize("allow_local_addresses", [False, True])
@pytest.mark.parametrize("url", _HOST_GIT_READS_DIFFERENTLY[:3])
@pytest.mark.usefixtures("refuse_local", "no_lookup")
def test_put_refuses_a_host_git_reads_differently(
    url: str, *, allow_local_addresses: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PUT refuses a host git reads differently from the server.

    One URL of each scheme; every form is refused in
    test_a_host_git_reads_differently_is_refused_whatever_the_settings.
    """
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(
        opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", allow_local_addresses
    )
    store, pubsub = _Scopes(), _PubSub()

    response = _client(store, pubsub, tmp_path).put("/scopes", json=_scope("s1", url).model_dump())

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["error"].startswith(f"policy.url {_READ_DIFFERENTLY}")
    assert store.scopes == {}
    assert pubsub.published == []


# --- a host that is not ASCII ------------------------------------------------------

_NOT_ASCII = "names a host that is not ASCII"
# Hosts that are not ASCII, raw or percent-encoded, as any parser reads them.
# Python looks such a name up in IDNA 2003 (ß as ss), while curl connects to its
# own encoding of it (xn--zca), or, built without IDN, to the name as written;
# and curl matches the address the server pins (http.curloptResolve) on the name
# as written, lowercased in ASCII alone. So git would not connect to the address
# the server checked.
_NOT_ASCII_HOSTS = [
    "https://ß.example/r.git",
    "https://%C3%9F.example/r.git",
    "https://É.example/r.git",
    "http://gïthub.com/x",
    "https://user@É.example/r.git",
    "https://%FF.example/r.git",
    "https://\uff45xample.com/r.git",
    "ssh://git@É.example/r.git",
    "ssh://git@%C3%A9.example/r.git",
    "git://É.example/r.git",
    "É.example:r.git",
    "git@É.example:r.git",
]


@pytest.mark.parametrize("allow_local_addresses", [False, True])
@pytest.mark.parametrize("url", _NOT_ASCII_HOSTS)
@pytest.mark.usefixtures("refuse_local", "no_lookup")
def test_a_host_that_is_not_ascii_is_refused_whatever_the_settings(
    url: str, *, allow_local_addresses: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refused at PUT, and before each clone and fetch of a stored scope, before any lookup."""
    monkeypatch.setattr(
        opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", allow_local_addresses
    )

    source = classify_source_url(url)

    assert source.kind is UNSUPPORTED
    assert source.problem is not None
    assert source.problem.startswith(_NOT_ASCII)
    assert "xn--" in source.problem
    assert source_url_refusal(url) == source.problem
    with pytest.raises(ScopeSourceRefusedError, match=_NOT_ASCII):
        check_stored_source(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://xn--zca.example/r.git",
        "https://repo%2Eexample.test/org/r.git",
        "https://ü:pässword@example.com/r.git",
        "https://example.com/ü/r.git",
        "ssh://git@example.com/ü.git",
        "git@example.com:ü.git",
    ],
)
def test_an_ascii_host_is_taken_whatever_its_user_and_path_hold(url: str) -> None:
    """An ASCII host is taken whatever its user and path hold.

    An internationalized name in its xn-- form, a host percent-encoded
    in ASCII, and a user, password or path that is not ASCII.
    """
    assert classify_source_url(url).kind is REMOTE
    assert source_url_refusal(url) is None


@pytest.mark.parametrize(
    "url",
    [
        "https://ß.example/r.git",
        "https://%C3%9F.example/r.git",
        "https://É.example/r.git",
    ],
)
@pytest.mark.usefixtures("refuse_local", "no_lookup")
def test_put_refuses_a_host_that_is_not_ascii(
    url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    store, pubsub = _Scopes(), _PubSub()

    response = _client(store, pubsub, tmp_path).put("/scopes", json=_scope("s1", url).model_dump())

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["error"].startswith(f"policy.url {_NOT_ASCII}")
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
                socket.gaierror(socket.EAI_NODATA, "No address associated with hostname"),
                id="EAI_NODATA",
            )
        ]
        if hasattr(socket, "EAI_NODATA")
        else []
    ),
    pytest.param(UnicodeError("label too long"), id="UnicodeError"),
]


@pytest.fixture
def lookup_raises(monkeypatch: pytest.MonkeyPatch) -> _LookupRaises:
    """Every lookup raises what the test hands this.

    Local addresses are refused, so a stored source's host name is looked up before its op.
    """

    def _set(error: Exception) -> None:
        def _getaddrinfo(*_args: object, **_kwargs: object) -> Never:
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
def test_a_lookup_the_resolver_could_not_do_refuses_nothing(
    url: str, error: Exception, lookup_raises: _LookupRaises
) -> None:
    """A lookup the resolver could not do refuses nothing.

    That says nothing of the name: the check fails with an error that names
    the resolver's error, not with a refusal of the source.
    """
    lookup_raises(error)

    with pytest.raises(HostLookupError) as failed:
        check_stored_source(url)

    assert failed.value.host == _NAME
    assert str(error) in str(failed.value)
    assert "could not be looked up" in str(failed.value)


@pytest.mark.parametrize("error", _LOOKUP_FAILURES)
@pytest.mark.parametrize(
    ("url", "addresses_of"),
    [
        (f"https://{_NAME}/org/r.git", pinned_http_addresses),
        (f"ssh://git@{_NAME}/org/r.git", connect_address),
    ],
    ids=["http(s)", "ssh"],
)
def test_a_lookup_at_connect_time_the_resolver_could_not_do_refuses_nothing(
    url: str, addresses_of: _AddressesOf, error: Exception, lookup_raises: _LookupRaises
) -> None:
    """A lookup at connect time the resolver could not do refuses nothing either.

    Without the op's check, the name is looked up for git to connect to: a
    lookup that could not be done is no refusal there either.
    """
    lookup_raises(error)

    with pytest.raises(HostLookupError) as failed:
        addresses_of(url)

    assert failed.value.host == _NAME


@pytest.mark.parametrize("error", _NO_ADDRESS)
@pytest.mark.parametrize(
    ("url", "addresses_of"),
    [
        (f"https://{_NAME}/org/r.git", pinned_http_addresses),
        (f"ssh://git@{_NAME}/org/r.git", connect_address),
    ],
    ids=["http(s)", "ssh"],
)
def test_a_name_with_no_address_is_still_refused(
    url: str, addresses_of: _AddressesOf, error: Exception, lookup_raises: _LookupRaises
) -> None:
    """A name with no address is still refused, with or without the op's check.

    A name the resolver says has no address, or one that cannot be looked up
    as written: git would look it up again unchecked, so the source is
    refused, with or without the op's check.
    """
    lookup_raises(error)

    resolved = check_stored_source(url)

    assert resolved.addresses == {_NAME: None}
    for checked in (resolved, None):
        with pytest.raises(ScopeSourceRefusedError, match=f"{_NAME} does not resolve"):
            addresses_of(url, checked)


@pytest.mark.parametrize(
    ("error", "raised", "says"),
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
    ("url", "addresses_of"),
    [
        (f"https://{_NAME}/org/r.git", pinned_resolve),
        (f"ssh://git@{_NAME}/org/r.git", pinned_connect),
    ],
    ids=["http(s)", "ssh"],
)
def test_git_s_command_line_refuses_only_a_name_with_no_address(
    *,
    url: str,
    addresses_of: _AddressesOf,
    error: Exception,
    raised: type[GitCliLocalError],
    says: str,
    lookup_raises: _LookupRaises,
) -> None:
    """Git's command line refuses only a name with no address.

    Where git's command line gets the addresses to connect to: a lookup the
    resolver could not do fails the op on the server's side
    (GitCliLocalError), and only a name with no address is a refused source
    (GitCliRefusedSourceError).
    """
    lookup_raises(error)

    with pytest.raises(GitCliLocalError) as failed:
        addresses_of(url)

    assert type(failed.value) is raised
    assert says in str(failed.value)


# URLs that connect to _NAME, and whose user or password, percent-decoded,
# holds an @ (or a / before one): read whole and decoded, such a URL shows a
# piece of its user info where a host would be (``piece``). Only an http(s)
# URL's host, and an ssh or git:// URL without its password, reach git.
_USER_INFO_READ_AS_A_HOST = {
    "https": (f"https://alice:Pa%40Abc123@{_NAME}/org/r.git", "abc123"),
    "https-colon": (f"https://alice:Pa%40Abc%3A123@{_NAME}/org/r.git", "abc"),
    "https-email-user": (
        f"https://alice%40mail.example:tok@{_NAME}/org/r.git",
        "mail.example",
    ),
    "https-slash-user": (f"https://tok%2Fen@{_NAME}/org/r.git", "tok"),
    "ssh-email-user": (f"ssh://alice%40corp@{_NAME}/org/r.git", "corp"),
    "ssh-password": (f"ssh://alice:x%40secret%2Fz@{_NAME}/org/r.git", "secret"),
}
_USER_INFO_CASES = [
    pytest.param(url, piece, id=case) for case, (url, piece) in _USER_INFO_READ_AS_A_HOST.items()
]


class _Resolver:
    """Answers the names in ``answers``, each with 192.0.2.10; any other lookup fails.

    Answers the names in ``answers``, each with 192.0.2.10; any other
    lookup fails as when the resolver does not answer (EAI_AGAIN). ``asked``:
    the names it was asked for.
    """

    def __init__(self, *answers: str) -> None:
        self.answers = set(answers)
        self.asked: list[str] = []

    def getaddrinfo(
        self, host: str, port: int | None, *_args: object, **_kwargs: object
    ) -> _AddressInfo:
        self.asked.append(host)
        if host not in self.answers:
            raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.10", port or 0))]


@pytest.fixture
def resolver(monkeypatch: pytest.MonkeyPatch) -> Callable[[_Resolver], _Resolver]:
    """Install a _Resolver the test makes, with local addresses refused."""

    def _install(fake: _Resolver) -> _Resolver:
        monkeypatch.setattr(source_url.socket, "getaddrinfo", fake.getaddrinfo)
        return fake

    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", False)
    return _install


@pytest.mark.parametrize(("url", "piece"), _USER_INFO_CASES)
def test_only_the_host_the_op_connects_to_is_looked_up(
    url: str, piece: str, resolver: Callable[[_Resolver], _Resolver]
) -> None:
    """A piece of the user info is not sent to the resolver, and its lookup cannot fail the op."""
    del piece  # the cases' other half, which this test does not read
    fake = resolver(_Resolver(_NAME))

    resolved = check_stored_source(url)

    assert fake.asked == [_NAME]
    assert resolved.addresses == {_NAME: ("192.0.2.10",)}


@pytest.mark.parametrize(("url", "piece"), _USER_INFO_CASES)
def test_a_failed_lookup_names_no_host_in_its_message(
    url: str, piece: str, resolver: Callable[[_Resolver], _Resolver]
) -> None:
    """A failed lookup names no host in its message.

    The message, which the op's log line carries, names no host: the line
    names the source's URL, redacted.
    """
    resolver(_Resolver())

    with pytest.raises(HostLookupError) as failed:
        check_stored_source(url)

    assert failed.value.host == _NAME
    assert piece not in str(failed.value).lower()
    assert _NAME not in str(failed.value)


@pytest.mark.parametrize(("url", "piece"), _USER_INFO_CASES)
def test_scopes_share_a_host_whatever_their_user_info(url: str, piece: str) -> None:
    """SCOPES_GIT_HOST_SHARE counts the op for the host it connects to."""
    del piece  # the cases' other half, which this test does not read
    assert source_url.source_host(url) == _NAME


@pytest.mark.parametrize(
    "url",
    [
        f"https://alice:x%40127.0.0.1%3A1@{_NAME}/org/r.git",
        f"ssh://alice%40localhost%3A22@{_NAME}/org/r.git",
    ],
)
def test_a_local_host_read_in_the_user_info_is_still_refused_without_a_lookup(
    url: str, resolver: Callable[[_Resolver], _Resolver]
) -> None:
    """A local host read in the user info is still refused, without a lookup.

    Read whole and decoded, the URL names a local host where its user info
    is: no op connects there, but the check that looks nothing up still
    takes every reading, and refuses it.
    """
    fake = resolver(_Resolver(_NAME))

    reason = source_url_refusal(url)

    assert reason is not None
    assert "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES" in reason
    with pytest.raises(ScopeSourceRefusedError):
        check_stored_source(url)
    assert fake.asked == []


# Each character a URL parser reads specially.
_SPECIAL_CHARS = list("@:/?#[]%\\ ")


def _password_url(scheme: str, char: str) -> str:
    """A URL on _NAME whose password holds ``char``, percent-encoded, twice."""
    password = quote(f"Pa{char}Abc{char}123", safe="")
    return f"{scheme}://alice:{password}@{_NAME}/org/r.git"


@pytest.mark.parametrize("scheme", ["https", "ssh", "git+ssh", "git"])
@pytest.mark.parametrize("char", _SPECIAL_CHARS)
def test_no_piece_of_a_password_is_looked_up_whatever_it_holds(
    scheme: str, char: str, resolver: Callable[[_Resolver], _Resolver]
) -> None:
    fake = resolver(_Resolver(_NAME))

    check_stored_source(_password_url(scheme, char))

    assert fake.asked == [_NAME]


# --- what the server says at start ---------------------------------------------


def _start_warnings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, scopes: bool) -> list[str]:
    """Return the WARNING lines naming SCOPES_GIT_ALLOWED_HOSTS of a server built from its settings.

    The WARNING lines naming SCOPES_GIT_ALLOWED_HOSTS of a server built from its
    settings, scopes on or off.
    """
    monkeypatch.setattr("opal_server.server.configure_logs", lambda: None)
    monkeypatch.setattr(opal_server_config, "SCOPES", scopes)
    monkeypatch.setattr(opal_server_config, "REDIS_URL", "redis://localhost:6379")
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    with capture_records() as logs:
        OpalServer(
            init_policy_watcher=False,
            init_publisher=False,
            broadcaster_uri=None,
            enable_jwks_endpoint=False,
        )
    return [
        r["message"]
        for r in logs.deployed
        if r["level"].name == "WARNING" and _HOSTS_SETTING in r["message"]
    ]


def test_a_scopes_server_that_takes_any_host_warns_at_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Private addresses allowed, which conftest does, and no allowed hosts."""
    _allow_hosts(monkeypatch)

    [message] = _start_warnings(monkeypatch, tmp_path, scopes=True)

    assert "OPAL_SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES is on" in message
    assert "any host the server can reach" in message
    assert "private addresses" in message
    assert "not fully trusted" in message


def test_a_scopes_server_that_refuses_private_addresses_does_not_warn_at_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The default."""
    _allow_hosts(monkeypatch)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES", False)

    assert _start_warnings(monkeypatch, tmp_path, scopes=True) == []


@pytest.mark.parametrize(
    ("scopes", "hosts"),
    [(True, ["github.com"]), (False, [])],
    ids=["allowed hosts set", "scopes off"],
)
def test_with_allowed_hosts_or_without_scopes_there_is_no_such_warning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, scopes: bool, hosts: list[str]
) -> None:
    _allow_hosts(monkeypatch, *hosts)

    assert _start_warnings(monkeypatch, tmp_path, scopes=scopes) == []
