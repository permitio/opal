"""The HTTP redirects of an http(s) scope source, followed by OPAL itself.

With SCOPES_GIT_ALLOW_LOCAL_ADDRESSES off and SCOPES_GIT_ALLOWED_HOSTS
empty, before git runs OPAL asks the source for its refs (info/refs)
with redirects off, connected to the checked address, its credentials
sent only to the source's own host and port, and follows at most 5
redirects, each checked as a stored source is (a fresh lookup included).
git then fetches from where they led, pinned, following none. A refused
redirect refuses the op, naming the redirect's host and the setting.
libgit2, where git cannot be pinned, follows none.

The servers are on 127.0.0.1. The names the tests give them are checked
at 127.0.0.1 (the local-address refusal is lifted for those names
alone), so a redirect to 127.0.0.1 itself, or to any other local
address, is refused.
"""

import base64
import shutil
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest
from opal_common.schemas.policy_source import (
    GitHubTokenAuthData,
    GitPolicyScopeSource,
    NoAuthData,
)
from opal_server import git_cli
from opal_server import git_fetcher as git_fetcher_module
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes import source_url
from opal_server.scopes.source_url import ResolvedHosts

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

_SUFFIX = "/info/refs?service=git-upload-pack"
_TOKEN = "token-of-the-source"
_real_getaddrinfo = socket.getaddrinfo


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    for name in ("repos", "repos_last_fetched", "repo_locks", "source_backoff"):
        monkeypatch.setattr(GitPolicyFetcher, name, {})
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", False)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOWED_HOSTS", [])
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_WITH_CLI", True)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 30.0)
    monkeypatch.setattr(git_fetcher_module, "_source_lookups", None)
    yield
    git_fetcher_module._source_lookups = None


@pytest.fixture(autouse=True)
def names(monkeypatch):
    """The names a test's servers go by, checked at 127.0.0.1; any other name
    under .example.test resolves to what ``elsewhere`` says, or to nothing."""
    ours = {"src.example.test", "other.example.test"}
    elsewhere = {}
    check = git_fetcher_module._check_before_op

    def _check_before_op(url, libgit2_clone, clones_dir):
        host = source_url.source_host(url)
        if host in ours:
            return ResolvedHosts({host: ("127.0.0.1",)})
        return check(url, libgit2_clone, clones_dir)

    def _getaddrinfo(host, port, *args, **kwargs):
        if host in elsewhere:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (elsewhere[host], 0))]
        if host.endswith(".example.test"):
            raise socket.gaierror(socket.EAI_NONAME, "unknown name")
        return _real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(git_fetcher_module, "_check_before_op", _check_before_op)
    monkeypatch.setattr(source_url.socket, "getaddrinfo", _getaddrinfo)
    return elsewhere


class _Redirector(ThreadingHTTPServer):
    """Answers each path in ``routes`` with a redirect to its Location, any
    other with 404; keeps every request's path and headers."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _RedirectHandler)
        self.routes = {}
        self.requests = []
        Thread(target=self.serve_forever, daemon=True).start()

    @property
    def port(self) -> int:
        return self.server_address[1]


class _RedirectHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        server = self.server
        server.requests.append((self.path, dict(self.headers)))
        location = server.routes.get(self.path)
        if location is None:
            self.send_response(404)
        else:
            self.send_response(302)
            self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()


@pytest.fixture
def redirector():
    server = _Redirector()
    yield server
    server.shutdown()
    server.server_close()


def _source(url: str, token: bool = False) -> GitPolicyScopeSource:
    return GitPolicyScopeSource(
        source_type="git",
        url=url,
        branch="master",
        auth=GitHubTokenAuthData(token=_TOKEN) if token else NoAuthData(),
    )


def _fetcher(tmp_path, url, token=False) -> GitPolicyFetcher:
    return GitPolicyFetcher(tmp_path / "base", "scope-a", _source(url, token))


def _authorization(headers: dict):
    return {k.lower(): v for k, v in headers.items()}.get("authorization")


def _basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


@pytest.mark.asyncio
async def test_a_renamed_repository_is_fetched_from_its_new_name(
    git_http, make_origin, tmp_path
):
    make_origin(git_http.root / "new.git")
    git_http.renames["/old.git/"] = "/new.git/"
    url = f"http://src.example.test:{git_http.server_address[1]}/old.git"
    fetcher = _fetcher(tmp_path, url)

    await fetcher._clone_repository()

    assert fetcher._discover_repository(fetcher._repo_path)
    asked_old = [p for _, p, _ in git_http.requests if p.startswith("/old.git/")]
    assert asked_old == ["/old.git" + _SUFFIX]  # OPAL's request; git asked new.git


@pytest.mark.asyncio
async def test_a_redirect_to_another_host_is_followed_without_the_credentials(
    git_http, make_origin, redirector, tmp_path
):
    make_origin(git_http.root / "repo.git")
    there = f"http://other.example.test:{git_http.server_address[1]}/repo.git"
    redirector.routes["/repo.git" + _SUFFIX] = there + _SUFFIX
    fetcher = _fetcher(
        tmp_path, f"http://src.example.test:{redirector.port}/repo.git", True
    )

    await fetcher._clone_repository()

    assert fetcher._discover_repository(fetcher._repo_path)
    assert [_authorization(h) for _, h in redirector.requests] == [
        _basic("git", _TOKEN)
    ]
    assert git_http.requests
    assert all(_authorization(h) is None for _, _, h in git_http.requests)


@pytest.mark.parametrize(
    "location, host",
    [
        ("http://127.0.0.1:{port}/repo.git" + _SUFFIX, "127.0.0.1"),
        ("http://169.254.169.254/latest/meta-data" + _SUFFIX, "169.254.169.254"),
        ("http://meta.example.test/repo.git" + _SUFFIX, "meta.example.test"),
        ("http://user:hop-secret@127.0.0.1:{port}/repo.git" + _SUFFIX, "127.0.0.1"),
    ],
)
@pytest.mark.asyncio
async def test_a_redirect_to_a_local_address_is_refused(
    location, host, names, git_http, make_origin, redirector, tmp_path
):
    names["meta.example.test"] = "169.254.169.254"
    make_origin(git_http.root / "repo.git")
    redirector.routes["/repo.git" + _SUFFIX] = location.format(
        port=git_http.server_address[1]
    )
    fetcher = _fetcher(tmp_path, f"http://src.example.test:{redirector.port}/repo.git")

    with pytest.raises(git_cli.GitCliRefusedSourceError) as refused:
        await fetcher._clone_repository()

    message = str(refused.value)
    assert host in message and "OPAL_SCOPES_GIT_ALLOW_LOCAL_ADDRESSES" in message
    assert "hop-secret" not in message and "/repo.git" not in message
    assert git_http.requests == []
    assert not fetcher._repo_path.exists()


@pytest.mark.asyncio
async def test_a_redirect_loop_is_stopped_after_five(redirector, tmp_path):
    base = f"http://src.example.test:{redirector.port}"
    redirector.routes["/a.git" + _SUFFIX] = f"{base}/b.git{_SUFFIX}"
    redirector.routes["/b.git" + _SUFFIX] = f"{base}/a.git{_SUFFIX}"
    fetcher = _fetcher(tmp_path, f"{base}/a.git")

    with pytest.raises(git_cli.GitCliRefusedSourceError, match="more than 5"):
        await fetcher._clone_repository()

    assert len(redirector.requests) == 6


@pytest.mark.asyncio
async def test_a_redirect_to_a_url_that_is_no_repository_s_is_refused(
    redirector, tmp_path
):
    redirector.routes[
        "/repo.git" + _SUFFIX
    ] = f"http://src.example.test:{redirector.port}/login"
    fetcher = _fetcher(tmp_path, f"http://src.example.test:{redirector.port}/repo.git")

    with pytest.raises(git_cli.GitCliRefusedSourceError, match="src.example.test"):
        await fetcher._clone_repository()


@pytest.mark.asyncio
async def test_a_redirect_to_another_scheme_is_refused(redirector, tmp_path):
    redirector.routes["/repo.git" + _SUFFIX] = (
        "ssh://git@other.example.test/repo.git" + _SUFFIX
    )
    fetcher = _fetcher(tmp_path, f"http://src.example.test:{redirector.port}/repo.git")

    with pytest.raises(
        git_cli.GitCliRefusedSourceError, match="other.example.test over another scheme"
    ):
        await fetcher._clone_repository()


@pytest.mark.asyncio
async def test_a_redirect_s_user_and_password_are_not_given_to_git(
    redirector, tmp_path, monkeypatch
):
    seen = []

    async def _run_git(args, *, env, timeout, redact, op):
        seen.append(list(args))
        await op.not_started()
        raise git_cli.GitCliError(128, "fatal: stopped by the test")

    monkeypatch.setattr(git_cli, "_run_git", _run_git)
    there = f"http://user:hop-secret@other.example.test:{redirector.port}/repo.git"
    redirector.routes["/old.git" + _SUFFIX] = there + _SUFFIX

    with pytest.raises(git_cli.GitCliError):
        await _fetcher(
            tmp_path, f"http://src.example.test:{redirector.port}/old.git"
        )._clone_repository()

    given = [arg for arg in seen[0] if "example.test" in arg]
    assert given == [f"http://other.example.test:{redirector.port}/repo.git"]


@pytest.mark.asyncio
async def test_git_itself_follows_no_redirect(
    tmp_path, monkeypatch, git_http, make_origin
):
    seen = []

    async def _run_git(args, *, env, timeout, redact, op):
        count = int(env.get("GIT_CONFIG_COUNT", "0"))
        seen.append(
            {
                env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"]
                for i in range(count)
            }
        )
        await op.not_started()
        raise git_cli.GitCliError(128, "fatal: stopped by the test")

    monkeypatch.setattr(git_cli, "_run_git", _run_git)
    make_origin(git_http.root / "repo.git")
    url = f"http://src.example.test:{git_http.server_address[1]}/repo.git"

    with pytest.raises(git_cli.GitCliError):
        await _fetcher(tmp_path, url)._clone_repository()

    assert seen[0]["http.followRedirects"] == "false"
    assert seen[0]["http.curloptResolve"].endswith(":127.0.0.1")


@pytest.mark.asyncio
async def test_with_allowed_hosts_set_opal_follows_no_redirect_either(
    redirector, tmp_path, monkeypatch
):
    """As before: with the list set, no redirect is followed, so OPAL asks
    nothing first."""
    monkeypatch.setattr(
        opal_server_config, "SCOPES_GIT_ALLOWED_HOSTS", ["src.example.test"]
    )
    redirector.routes[
        "/repo.git" + _SUFFIX
    ] = f"http://other.example.test:{redirector.port}/x.git{_SUFFIX}"
    fetcher = _fetcher(tmp_path, f"http://src.example.test:{redirector.port}/repo.git")

    with pytest.raises(git_cli.GitCliError):
        await fetcher._clone_repository()

    assert [p for p, _ in redirector.requests if "x.git" in p] == []


class _Options:
    follow_redirects = None


@pytest.mark.parametrize(
    "url, allowed, none",
    [
        ("https://src.example.test/r.git", [], True),
        ("http://src.example.test/r.git", [], True),
        ("https://src.example.test/r.git", ["src.example.test"], True),
        ("ssh://git@src.example.test/r.git", [], False),
    ],
)
def test_libgit2_follows_no_redirect_of_a_checked_http_source(
    url, allowed, none, monkeypatch
):
    """Libgit2 fetches an http(s) source this way only where git cannot be
    pinned; it then follows no redirect, as with SCOPES_GIT_ALLOWED_HOSTS set,
    since none of them would be checked."""
    from opal_server.git_fetcher import GitCallback
    from pygit2.ffi import C as libgit2

    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOWED_HOSTS", allowed)
    callback = GitCallback(_source(url))
    options = _Options()

    callback.fetch_options = options

    assert (options.follow_redirects == libgit2.GIT_REMOTE_REDIRECT_NONE) is none


def test_the_policy_repo_url_s_redirects_are_left_to_libgit2(monkeypatch):
    from opal_server.git_fetcher import GitCallback

    url = "https://src.example.test/policy.git"
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", url)
    options = _Options()

    GitCallback(_source(url)).fetch_options = options

    assert options.follow_redirects is None
