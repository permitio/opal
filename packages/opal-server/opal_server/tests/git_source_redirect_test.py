"""The HTTP redirects of an http(s) scope source, followed by OPAL itself.

With SCOPES_GIT_ALLOW_LOCAL_ADDRESSES or SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES
off and SCOPES_GIT_ALLOWED_HOSTS
empty, before git runs OPAL asks the source for its refs (info/refs)
with redirects off, connected to the checked address, its credentials
sent only to the source's own host and port, and follows at most 5
redirects, each checked as a stored source is (a fresh lookup included).
git then fetches from where they led, pinned, following none. A refused
redirect refuses the op, naming the redirect's host and the setting.

The servers are on 127.0.0.1. The names the tests give them are checked
at 127.0.0.1 (the local-address refusal is lifted for those names
alone), so a redirect to 127.0.0.1 itself, or to any other local
address, is refused.
"""

import base64
import datetime as dt
import shutil
import socket
import ssl
import tempfile
from collections.abc import Callable, Iterable, Iterator, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any, Never, TypedDict, cast, override

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from fastapi_websocket_pubsub import PubSubEndpoint
from opal_common.schemas.policy_source import (
    GitHubTokenAuthData,
    GitPolicyScopeSource,
    NoAuthData,
)
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import capture_records
from opal_server import git_cli
from opal_server import git_fetcher as git_fetcher_module
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes import source_url
from opal_server.scopes.scope_repository import ScopeRepository
from opal_server.scopes.service import ScopesService
from opal_server.scopes.source_url import ResolvedHosts
from opal_server.tests.conftest import GitHttpServer, GitOrigin
from opal_server.tests.git_clone import fresh_fetcher_state, remote_refs
from opal_server.tests.scope_fakes import RecordingPubSub, ScopeStore

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

_SUFFIX = "/info/refs?service=git-upload-pack"
_TOKEN = "token-of-the-source"
_UNANSWERED = "unanswered.example.test"
_RESOLVER_DOWN = "Temporary failure in name resolution"
_real_getaddrinfo = socket.getaddrinfo


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    fresh_fetcher_state(monkeypatch)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", False)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOWED_HOSTS", [])
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 30.0)
    monkeypatch.setattr(git_fetcher_module, "_source_lookups", None)
    yield
    git_fetcher_module._source_lookups = None


@pytest.fixture(autouse=True)
def names(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """The names a test's servers go by, checked at 127.0.0.1.

    _UNANSWERED gets no answer from the resolver (EAI_AGAIN); any other name
    under .example.test resolves to what ``elsewhere`` says, or to nothing.
    """
    ours = {"src.example.test", "other.example.test"}
    elsewhere: dict[str, str] = {}
    check = git_fetcher_module._check_before_op

    def _check_before_op(
        url: str, clones_dir: Path | None, *, redirected: bool = False
    ) -> ResolvedHosts:
        host = source_url.source_host(url)
        if host in ours:
            return ResolvedHosts({host: ("127.0.0.1",)})
        return check(url, clones_dir, redirected=redirected)

    def _getaddrinfo(
        host: str, port: int | None, *args: Any, **kwargs: Any
    ) -> Sequence[
        tuple[socket.AddressFamily, socket.SocketKind, int, str, tuple[str | int | bytes, ...]]
    ]:
        if host in elsewhere:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (elsewhere[host], 0))]
        if host == _UNANSWERED:
            raise socket.gaierror(socket.EAI_AGAIN, _RESOLVER_DOWN)
        if host.endswith(".example.test"):
            raise socket.gaierror(socket.EAI_NONAME, "unknown name")
        return _real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(git_fetcher_module, "_check_before_op", _check_before_op)
    monkeypatch.setattr(source_url.socket, "getaddrinfo", _getaddrinfo)
    return elsewhere


class _Redirector(ThreadingHTTPServer):
    """Answers each path in ``routes`` with a redirect to its Location, any other with 404.

    It keeps every request's path and headers.
    """

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _RedirectHandler)
        self.routes: dict[str, str] = {}
        self.requests: list[tuple[str, dict[str, str]]] = []
        Thread(target=self.serve_forever, daemon=True).start()

    @property
    def port(self) -> int:
        return self.server_address[1]


class _RedirectHandler(BaseHTTPRequestHandler):
    @override
    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_GET(self) -> None:
        server = cast(_Redirector, self.server)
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
def redirector() -> Iterator[_Redirector]:
    server = _Redirector()
    yield server
    server.shutdown()
    server.server_close()


def _source(url: str, *, token: bool = False) -> GitPolicyScopeSource:
    return GitPolicyScopeSource(
        source_type="git",
        url=url,
        branch="master",
        auth=GitHubTokenAuthData(token=_TOKEN) if token else NoAuthData(),
    )


def _fetcher(tmp_path: Path, url: str, *, token: bool = False) -> GitPolicyFetcher:
    return GitPolicyFetcher(tmp_path / "base", "scope-a", _source(url, token=token))


def _authorization(headers: dict[str, str]) -> str | None:
    return {k.lower(): v for k, v in headers.items()}.get("authorization")


def _basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


@pytest.mark.asyncio
async def test_a_renamed_repository_is_fetched_from_its_new_name(
    git_http: GitHttpServer, make_origin: Callable[[Path], GitOrigin], tmp_path: Path
) -> None:
    make_origin(git_http.root / "new.git")
    git_http.renames["/old.git/"] = "/new.git/"
    url = f"http://src.example.test:{git_http.server_address[1]}/old.git"
    fetcher = _fetcher(tmp_path, url)

    await fetcher._clone_measured()

    assert fetcher._discover_repository(fetcher._repo_path)
    asked_old = [p for _, p, _ in git_http.requests if p.startswith("/old.git/")]
    assert asked_old == ["/old.git" + _SUFFIX]  # OPAL's request; git asked new.git


@pytest.mark.asyncio
async def test_a_redirect_to_another_host_is_followed_without_the_credentials(
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    redirector: _Redirector,
    tmp_path: Path,
) -> None:
    make_origin(git_http.root / "repo.git")
    there = f"http://other.example.test:{git_http.server_address[1]}/repo.git"
    redirector.routes["/repo.git" + _SUFFIX] = there + _SUFFIX
    fetcher = _fetcher(tmp_path, f"http://src.example.test:{redirector.port}/repo.git", token=True)

    await fetcher._clone_measured()

    assert fetcher._discover_repository(fetcher._repo_path)
    # The source's host redirected without asking for the credential: OPAL
    # sends none up front, as git does not.
    assert [_authorization(h) for _, h in redirector.requests] == [None]
    assert git_http.requests
    assert all(_authorization(h) is None for _, _, h in git_http.requests)


@pytest.mark.parametrize(
    ("location", "host"),
    [
        ("http://127.0.0.1:{port}/repo.git" + _SUFFIX, "127.0.0.1"),
        ("http://169.254.169.254/latest/meta-data" + _SUFFIX, "169.254.169.254"),
        ("http://meta.example.test/repo.git" + _SUFFIX, "meta.example.test"),
        ("http://user:hop-secret@127.0.0.1:{port}/repo.git" + _SUFFIX, "127.0.0.1"),
    ],
)
@pytest.mark.asyncio
async def test_a_redirect_to_a_local_address_is_refused(
    *,
    location: str,
    host: str,
    names: dict[str, str],
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    redirector: _Redirector,
    tmp_path: Path,
) -> None:
    names["meta.example.test"] = "169.254.169.254"
    make_origin(git_http.root / "repo.git")
    redirector.routes["/repo.git" + _SUFFIX] = location.format(port=git_http.server_address[1])
    fetcher = _fetcher(tmp_path, f"http://src.example.test:{redirector.port}/repo.git")

    with pytest.raises(git_cli.GitCliRefusedSourceError) as refused:
        await fetcher._clone_measured()

    message = str(refused.value)
    assert host in message
    assert "OPAL_SCOPES_GIT_ALLOW_LOCAL_ADDRESSES" in message
    assert "hop-secret" not in message
    assert "/repo.git" not in message
    assert git_http.requests == []
    assert not fetcher._repo_path.exists()


@pytest.mark.asyncio
async def test_the_second_fetch_past_a_renamed_branch_is_checked_as_the_first(
    *,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    redirector: _Redirector,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A source that redirects to a local address by the second fetch is refused there.

    The remote made its branch ``release`` into ``release/1.0``, so that the
    server fetches twice (git_cli_ref_clash_test). The source redirects the
    first fetch to a host the settings take.
    """
    origin = make_origin(git_http.root / "repo.git")
    origin.branch("release")
    path, port = "/repo.git" + _SUFFIX, git_http.server_address[1]
    redirector.routes[path] = f"http://other.example.test:{port}{path}"
    fetcher = _fetcher(tmp_path, f"http://src.example.test:{redirector.port}/repo.git")
    repo = await fetcher._clone_measured()
    before = remote_refs(fetcher._repo_path)
    origin.delete("release")
    origin.branch("release/1.0")
    runs = 0
    run_git = git_cli._run_git

    async def _run_git_then_redirect_elsewhere(args: list[str], **kwargs: Any) -> None:
        nonlocal runs
        runs += 1
        redirector.routes[path] = f"http://127.0.0.1:{port}{path}"
        await run_git(args, **kwargs)

    monkeypatch.setattr(git_cli, "_run_git", _run_git_then_redirect_elsewhere)

    with pytest.raises(git_cli.GitCliRefusedSourceError, match=r"127\.0\.0\.1"):
        await fetcher._fetch(repo)

    assert runs == 1
    assert remote_refs(fetcher._repo_path) == before


@pytest.mark.parametrize("allow_local", [False, True])
@pytest.mark.parametrize("host", ["10.0.0.5", "[::ffff:192.168.1.2]", "inside.example.test"])
@pytest.mark.asyncio
async def test_a_redirect_to_a_private_address_is_refused(
    *,
    allow_local: bool,
    host: str,
    names: dict[str, str],
    redirector: _Redirector,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whether or not local addresses are allowed: each of the two settings is checked alone."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", allow_local)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES", False)
    names["inside.example.test"] = "172.16.0.9"
    redirector.routes["/repo.git" + _SUFFIX] = f"http://{host}/repo.git" + _SUFFIX
    fetcher = _fetcher(tmp_path, f"http://src.example.test:{redirector.port}/repo.git")

    with pytest.raises(git_cli.GitCliRefusedSourceError) as refused:
        await fetcher._clone_measured()

    message = str(refused.value)
    assert host.strip("[]") in message
    assert "OPAL_SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES=true" in message
    assert "OPAL_SCOPES_GIT_ALLOWED_HOSTS" in message
    assert not fetcher._repo_path.exists()


@pytest.mark.parametrize("host", ["10.0.0.5", "inside.example.test"])
@pytest.mark.parametrize("checked_by", ["the fetcher", "git_cli"])
@pytest.mark.asyncio
async def test_a_redirect_to_the_policy_repo_is_refused_as_to_any_private_address(
    *,
    checked_by: str,
    host: str,
    names: dict[str, str],
    redirector: _Redirector,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The operator's own URL is taken for a source that names it, not for one led to it."""
    policy_repo_url = f"http://{host}/policy.git"
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES", False)
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", policy_repo_url)
    names["inside.example.test"] = "172.16.0.9"
    redirector.routes["/repo.git" + _SUFFIX] = policy_repo_url + _SUFFIX
    url = f"http://src.example.test:{redirector.port}/repo.git"
    clone = tmp_path / "clone"
    ask = git_cli._ask

    async def _ask_the_redirector_only(addresses: list[str], *args: Any) -> bytes:
        assert addresses == ["127.0.0.1"], "OPAL followed the redirect"
        return await ask(addresses, *args)

    monkeypatch.setattr(git_cli, "_ask", _ask_the_redirector_only)

    if checked_by == "the fetcher":
        cloning = _fetcher(tmp_path, url)._clone_measured()
    else:
        cloning = git_cli.cli_clone(
            url,
            clone,
            _source(url),
            remote="origin",
            timeout=30.0,
            resolved=ResolvedHosts({"src.example.test": ("127.0.0.1",)}),
        )

    with pytest.raises(git_cli.GitCliRefusedSourceError, match=host) as refused:
        await cloning

    assert "OPAL_SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES=true" in str(refused.value)
    assert not clone.exists()


@pytest.mark.parametrize("to", ["the same port", "another port"])
@pytest.mark.asyncio
async def test_the_policy_repo_s_own_redirect_is_followed_on_a_host_refused_to_other_sources(
    *,
    to: str,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    redirector: _Redirector,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As a git host redirects ``/group/repo`` to ``/group/repo.git``, or http to https."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES", False)
    origin = make_origin(git_http.root / "group" / "repo.git")
    port = git_http.server_address[1]
    if to == "the same port":
        git_http.renames["/group/repo/"] = "/group/repo.git/"
        git_http.authorization = _basic("git", _TOKEN)
    else:
        there = f"http://127.0.0.1:{port}/group/repo.git{_SUFFIX}"
        redirector.routes["/group/repo" + _SUFFIX] = there
        port = redirector.port
    url = f"http://127.0.0.1:{port}/group/repo"
    with pytest.raises(source_url.ScopeSourceRefusedError):
        await _fetcher(tmp_path, url, token=True)._clone_measured()

    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", url)
    fetcher = _fetcher(tmp_path, url, token=True)
    repo = await fetcher._clone_measured()
    new = origin.commit()
    await fetcher._fetch(repo)

    assert remote_refs(fetcher._repo_path)["refs/remotes/origin/master"] == new


@pytest.mark.parametrize(
    ("location", "lifted_by"),
    [
        ("http://10.0.0.5/repo.git", "OPAL_SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES=true"),
        ("http://127.0.0.1/repo.git", "OPAL_SCOPES_GIT_ALLOW_LOCAL_ADDRESSES=true"),
        ("ftp://other.example.test/repo.git", None),
    ],
)
@pytest.mark.asyncio
async def test_a_refused_redirect_s_log_line_says_what_can_fix_it(
    location: str,
    lifted_by: str | None,
    redirector: _Redirector,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Not that only the scope's source can, where the refusal names a setting that does."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES", False)
    redirector.routes["/repo.git" + _SUFFIX] = location + _SUFFIX
    fetcher = _fetcher(tmp_path, f"http://src.example.test:{redirector.port}/repo.git")

    with capture_records() as logs:
        await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    [line] = [r["message"] for r in logs.emitted if r["message"].startswith("Refused to clone ")]
    if lifted_by is None:
        assert line.endswith(" Only a change to the scope's source fixes this.")
    else:
        assert lifted_by in line
        assert "Only a change" not in line


@pytest.mark.asyncio
async def test_a_scope_redirected_to_a_private_address_is_in_the_start_count(
    redirector: _Redirector, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not the scope redirected to a local address, which the setting would not allow."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES", False)
    redirector.routes["/private.git" + _SUFFIX] = "http://10.0.0.5/repo.git" + _SUFFIX
    redirector.routes["/local.git" + _SUFFIX] = "http://169.254.169.254/repo.git" + _SUFFIX
    base = f"http://src.example.test:{redirector.port}"
    scopes = [
        Scope(scope_id=name, policy=_source(f"{base}/{name}.git")) for name in ("private", "local")
    ]
    service = ScopesService(
        base_dir=tmp_path / "base",
        scopes=cast(ScopeRepository, ScopeStore(scopes)),
        pubsub_endpoint=cast(PubSubEndpoint, RecordingPubSub()),
    )

    with capture_records() as logs:
        await service.sync_scopes(run_due_repacks=False)

    counts = [r for r in logs.emitted if "stored scopes are not cloned" in r["message"]]
    assert [r["level"].name for r in counts] == ["ERROR"]
    assert counts[0]["message"].startswith("1 of 2 stored scopes ")


@pytest.mark.parametrize(
    ("location", "match"),
    [
        pytest.param(
            "http://nowhere.example.test/repo.git" + _SUFFIX,
            "nowhere.example.test does not resolve",
            id="a-name-with-no-address",
        ),
        pytest.param(
            "http://src.example.test:{port}/login",
            "src.example.test",
            id="a-url-that-is-no-repository-s",
        ),
        pytest.param(
            "ssh://git@other.example.test/repo.git" + _SUFFIX,
            "other.example.test over another scheme",
            id="another-scheme",
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_redirect_opal_cannot_follow_is_refused(
    location: str, match: str, redirector: _Redirector, tmp_path: Path
) -> None:
    redirector.routes["/repo.git" + _SUFFIX] = location.format(port=redirector.port)
    fetcher = _fetcher(tmp_path, f"http://src.example.test:{redirector.port}/repo.git")

    with pytest.raises(git_cli.GitCliRefusedSourceError, match=match):
        await fetcher._clone_measured()


@pytest.mark.asyncio
async def test_a_redirect_whose_lookup_the_resolver_could_not_do_is_no_refusal(
    redirector: _Redirector, tmp_path: Path
) -> None:
    """A redirect whose host the resolver did not answer for fails the op on the server's side.

    The resolver did not answer for the redirect's host: that says nothing
    of it, so the op fails on the server's side (GitCliLocalError, reason
    local, no backoff), naming the host and the resolver's error.
    """
    redirector.routes["/repo.git" + _SUFFIX] = f"http://{_UNANSWERED}/repo.git" + _SUFFIX
    fetcher = _fetcher(tmp_path, f"http://src.example.test:{redirector.port}/repo.git")

    with pytest.raises(git_cli.GitCliLocalError) as failed:
        await fetcher._clone_measured()

    assert not isinstance(failed.value, git_cli.GitCliRefusedSourceError)
    message = str(failed.value)
    assert _UNANSWERED in message
    assert _RESOLVER_DOWN in message
    assert not fetcher._repo_path.exists()


@pytest.mark.asyncio
async def test_a_redirect_loop_is_stopped_after_five(
    redirector: _Redirector, tmp_path: Path
) -> None:
    base = f"http://src.example.test:{redirector.port}"
    redirector.routes["/a.git" + _SUFFIX] = f"{base}/b.git{_SUFFIX}"
    redirector.routes["/b.git" + _SUFFIX] = f"{base}/a.git{_SUFFIX}"
    fetcher = _fetcher(tmp_path, f"{base}/a.git")

    with pytest.raises(git_cli.GitCliRefusedSourceError, match="more than 5"):
        await fetcher._clone_measured()

    assert len(redirector.requests) == 6


@pytest.mark.asyncio
async def test_a_redirect_s_user_and_password_are_not_given_to_git(
    redirector: _Redirector, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[list[str]] = []

    async def _run_git(args: list[str], *, op: git_cli._Op, **_kwargs: Any) -> Never:
        seen.append(list(args))
        await op.not_started()
        raise git_cli.GitCliError(128, "fatal: stopped by the test")

    monkeypatch.setattr(git_cli, "_run_git", _run_git)
    there = f"http://user:hop-secret@other.example.test:{redirector.port}/repo.git"
    redirector.routes["/old.git" + _SUFFIX] = there + _SUFFIX

    with pytest.raises(git_cli.GitCliError):
        await _fetcher(
            tmp_path, f"http://src.example.test:{redirector.port}/old.git"
        )._clone_measured()

    given = [arg for arg in seen[0] if "example.test" in arg]
    assert given == [f"http://other.example.test:{redirector.port}/repo.git"]


@pytest.mark.asyncio
async def test_git_itself_follows_no_redirect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
) -> None:
    seen: list[dict[str, str]] = []

    async def _run_git(
        _args: list[str], *, env: dict[str, str], op: git_cli._Op, **_kwargs: Any
    ) -> Never:
        count = int(env.get("GIT_CONFIG_COUNT", "0"))
        seen.append(
            {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in range(count)}
        )
        await op.not_started()
        raise git_cli.GitCliError(128, "fatal: stopped by the test")

    monkeypatch.setattr(git_cli, "_run_git", _run_git)
    make_origin(git_http.root / "repo.git")
    url = f"http://src.example.test:{git_http.server_address[1]}/repo.git"

    with pytest.raises(git_cli.GitCliError):
        await _fetcher(tmp_path, url)._clone_measured()

    assert seen[0]["http.followRedirects"] == "false"
    assert seen[0]["http.curloptResolve"].endswith(":127.0.0.1")


@pytest.mark.asyncio
async def test_with_allowed_hosts_set_opal_follows_no_redirect_either(
    redirector: _Redirector, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As before: with the list set, no redirect is followed, so OPAL asks nothing first."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOWED_HOSTS", ["src.example.test"])
    redirector.routes["/repo.git" + _SUFFIX] = (
        f"http://other.example.test:{redirector.port}/x.git{_SUFFIX}"
    )
    fetcher = _fetcher(tmp_path, f"http://src.example.test:{redirector.port}/repo.git")

    with pytest.raises(git_cli.GitCliError):
        await fetcher._clone_measured()

    assert [p for p, _ in redirector.requests if "x.git" in p] == []


def _tls(names: list[str]) -> tuple[ssl.SSLContext, ssl.SSLContext]:
    """Make a CA for the test and a server context presenting a certificate it signed for ``names``.

    Returns a client context that trusts the CA, and the server's.

    Both certificates carry what the client's default context checks
    with VERIFY_X509_STRICT, which Python sets from 3.13 on: the CA its
    key usage and its key identifier, the leaf the CA's key identifier.
    """
    now = dt.datetime.now(dt.UTC)
    ca_key, key = (
        ec.generate_private_key(ec.SECP256R1()),
        ec.generate_private_key(ec.SECP256R1()),
    )
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "OPAL test CA")])

    def _signed(
        subject: x509.Name,
        public_key: ec.EllipticCurvePublicKey,
        extensions: Iterable[tuple[x509.ExtensionType, bool]],
    ) -> x509.Certificate:
        builder = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(ca_name)
            .public_key(public_key)
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=1))
        )
        for extension, critical in extensions:
            builder = builder.add_extension(extension, critical=critical)
        return builder.sign(ca_key, hashes.SHA256())

    ca = _signed(
        ca_name,
        ca_key.public_key(),
        [
            (x509.BasicConstraints(ca=True, path_length=None), True),
            (
                x509.KeyUsage(
                    digital_signature=False,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=True,
                    crl_sign=True,
                    encipher_only=False,
                    decipher_only=False,
                ),
                True,
            ),
            (x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), False),
        ],
    )
    leaf = _signed(
        x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0])]),
        key.public_key(),
        [
            (x509.SubjectAlternativeName([x509.DNSName(n) for n in names]), False),
            (
                x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
                False,
            ),
        ],
    )
    pem = serialization.Encoding.PEM
    client = ssl.create_default_context(cadata=ca.public_bytes(pem).decode())
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    with tempfile.TemporaryDirectory() as where:
        cert_path, key_path = Path(where) / "leaf.pem", Path(where) / "key.pem"
        cert_path.write_bytes(leaf.public_bytes(pem))
        key_path.write_bytes(
            key.private_bytes(
                pem,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        server.load_cert_chain(cert_path, key_path)
    return client, server


class _StoppedRun(TypedDict):
    """How the stand-in for git was run: its URLs, and whether it got the credential."""

    urls: list[str]
    credential: bool


@pytest.fixture
def git_stopped(monkeypatch: pytest.MonkeyPatch) -> list[_StoppedRun]:
    """Git as the command line would run it, stopped before it starts.

    Gives the URL it is given, and whether it gets the source's credential.
    """
    runs: list[_StoppedRun] = []

    async def _run_git(
        args: list[str], *, env: dict[str, str], op: git_cli._Op, **_kwargs: Any
    ) -> Never:
        runs.append(
            {
                "urls": [a for a in args if "example.test" in a],
                "credential": "OPAL_GIT_CREDENTIAL_PASSWORD" in env,
            }
        )
        await op.not_started()
        raise git_cli.GitCliError(128, "fatal: stopped by the test")

    monkeypatch.setattr(git_cli, "_run_git", _run_git)
    return runs


@pytest.fixture
def https(monkeypatch: pytest.MonkeyPatch, git_http: GitHttpServer) -> GitHttpServer:
    """git_http also over TLS on its port, for OPAL's own requests.

    It serves as src.example.test and other.example.test; every request needs
    the source's credential.
    """
    client, server = _tls(["src.example.test", "other.example.test"])
    git_http.tls = server
    git_http.authorization = _basic("git", _TOKEN)
    monkeypatch.setattr(git_cli, "_tls_context", client)
    return git_http


def _asked(server: GitHttpServer, scheme: str) -> list[str | None]:
    return [
        _authorization(headers)
        for (_, path, headers), how in zip(server.requests, server.schemes, strict=False)
        if how == scheme
    ]


@pytest.mark.asyncio
async def test_an_http_source_redirected_to_https_sends_no_credential_over_http(
    https: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    git_stopped: list[_StoppedRun],
) -> None:
    make_origin(https.root / "repo.git")
    port = https.server_address[1]
    https.redirect_to = f"https://src.example.test:{port}"
    fetcher = _fetcher(tmp_path, f"http://src.example.test:{port}/repo.git", token=True)

    with pytest.raises(git_cli.GitCliError):
        await fetcher._clone_measured()

    assert _asked(https, "http") == [None]
    assert _asked(https, "https") == [None, _basic("git", _TOKEN)]
    assert git_stopped[0] == {
        "urls": [f"https://src.example.test:{port}/repo.git"],
        "credential": True,
    }


@pytest.mark.asyncio
async def test_an_https_source_that_answers_401_gets_the_credential_once(
    https: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    git_stopped: list[_StoppedRun],
) -> None:
    make_origin(https.root / "repo.git")
    port = https.server_address[1]
    fetcher = _fetcher(tmp_path, f"https://src.example.test:{port}/repo.git", token=True)

    with pytest.raises(git_cli.GitCliError):
        await fetcher._clone_measured()

    assert _asked(https, "https") == [None, _basic("git", _TOKEN)]
    assert git_stopped[0]["urls"] == [f"https://src.example.test:{port}/repo.git"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("git_stopped")
async def test_a_401_that_does_not_go_away_gets_the_credential_once(
    https: GitHttpServer, make_origin: Callable[[Path], GitOrigin], tmp_path: Path
) -> None:
    make_origin(https.root / "repo.git")
    https.authorization = "Basic another"
    port = https.server_address[1]
    fetcher = _fetcher(tmp_path, f"https://src.example.test:{port}/repo.git", token=True)

    with pytest.raises(git_cli.GitCliError):
        await fetcher._clone_measured()

    assert _asked(https, "https") == [None, _basic("git", _TOKEN)]


@pytest.mark.asyncio
async def test_another_host_s_401_gets_no_credential(
    *,
    https: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    redirector: _Redirector,
    tmp_path: Path,
    git_stopped: list[_StoppedRun],
) -> None:
    make_origin(https.root / "repo.git")
    there = f"http://other.example.test:{https.server_address[1]}/repo.git"
    redirector.routes["/repo.git" + _SUFFIX] = there + _SUFFIX
    fetcher = _fetcher(tmp_path, f"http://src.example.test:{redirector.port}/repo.git", token=True)

    with pytest.raises(git_cli.GitCliError):
        await fetcher._clone_measured()

    assert [_authorization(h) for _, h in redirector.requests] == [None]
    assert _asked(https, "http") == [None]
    assert git_stopped[0]["urls"] == [there]


@pytest.mark.asyncio
async def test_after_https_no_credential_goes_over_plain_http(
    https: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    git_stopped: list[_StoppedRun],
) -> None:
    """After https, no credential goes over plain http.

    An https source that redirects to plain http on its own host: the 401
    there gets no credential from OPAL, and git is given none either.
    """
    make_origin(https.root / "repo.git")
    port = https.server_address[1]
    https.renames["/repo.git/"] = f"http://src.example.test:{port}/plain/repo.git/"
    fetcher = _fetcher(tmp_path, f"https://src.example.test:{port}/repo.git", token=True)

    with pytest.raises(git_cli.GitCliError):
        await fetcher._clone_measured()

    assert _asked(https, "http") == [None]
    assert git_stopped[0] == {
        "urls": [f"http://src.example.test:{port}/plain/repo.git"],
        "credential": False,
    }
