"""A scope source this server refuses to give to git is no problem of the server's.

A scope source this server refuses to give to git (GitCliRefusedSourceError:
a host name that does not resolve, a URL that would put a credential on git's
command line) is no problem of the server's.

Its clone or fetch is counted with reason ``source_refused`` and logged once
at WARNING, with the refusal and that only a change to the scope's source
fixes it (a refused redirect, which a setting can allow, is in
git_source_redirect_test); the source is backed off as before. Any other failure on the
server's own side (a filesystem below SCOPES_GIT_MIN_FREE_BYTES, a host name
lookup the resolver could not do) stays an ERROR counted as ``local``, with no
backoff. Either line names the source's URL redacted.
"""

import shutil
import socket
import uuid
from pathlib import Path
from typing import Any, Literal

import pygit2
import pytest
from opal_common.http_utils import redact_url
from opal_common.monitoring import metrics
from opal_common.tests.log_capture import capture_records
from opal_server import git_cli
from opal_server.config import opal_server_config
from opal_server.git_cli import cli_clone
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes import source_url
from opal_server.tests.conftest import GitOrigin
from opal_server.tests.git_clone import fresh_fetcher_state
from opal_server.tests.git_clone import git_op_failures as _failures
from opal_server.tests.git_clone import git_source as _source

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

_SCOPE = "scope-1"
_RESOLVED = "git.example.test"
_UNRESOLVED = "nowhere.example.test"
_NO_DATA = "nodata.example.test"
_UNANSWERED = "unanswered.example.test"
_RESOLVER_DOWN = "Temporary failure in name resolution"
_REFUSED_ENDING = ". Only a change to the scope's source fixes this."
_real_getaddrinfo = socket.getaddrinfo

# What socket.getaddrinfo returns, as typeshed declares it.
type _AddressInfo = list[
    tuple[Literal[socket.AddressFamily.AF_INET], socket.SocketKind, int, str, tuple[str, int]]
    | tuple[
        Literal[socket.AddressFamily.AF_INET6],
        socket.SocketKind,
        int,
        str,
        tuple[str, int, int, int] | tuple[int, bytes],
    ]
]
type _Counted = list[tuple[str, dict[str, str] | None]]


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    fresh_fetcher_state(monkeypatch)
    monkeypatch.setattr(GitPolicyFetcher, "fetch_failures", {})
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> _Counted:
    calls: _Counted = []
    monkeypatch.setattr(
        metrics,
        "increment",
        lambda metric, _value=1, tags=None: calls.append((metric, tags)),
    )
    monkeypatch.setattr(metrics, "gauge", lambda *_args, **_kwargs: None)
    return calls


@pytest.fixture
def names(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test host name resolves as the test needs, any other as the system resolves it.

    _RESOLVED resolves to a public address, _UNRESOLVED and _NO_DATA to
    nothing, _UNANSWERED gets no answer from the resolver (EAI_AGAIN), any
    other name as the system resolves it. Local addresses are refused, so a
    source's host name is resolved and checked before git runs.
    """

    def _getaddrinfo(host: str, port: int | None, *args: Any, **kwargs: Any) -> _AddressInfo:
        if host == _RESOLVED:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.10", 443))]
        if host == _UNRESOLVED:
            raise socket.gaierror(socket.EAI_NONAME, "unknown name")
        if host == _NO_DATA:
            raise socket.gaierror(socket.EAI_NODATA, "no address for the name")
        if host == _UNANSWERED:
            raise socket.gaierror(socket.EAI_AGAIN, _RESOLVER_DOWN)
        return _real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(source_url.socket, "getaddrinfo", _getaddrinfo)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", False)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOWED_HOSTS", [])


async def _fetcher_for(op: str, base: Path, origin_url: str, url: str) -> GitPolicyFetcher:
    """The fetcher of scope _SCOPE with a source at ``url``.

    With ``op`` "fetch", the clone it syncs is there already: one of ``origin_url`` whose remote is
    ``url``.
    """
    if op == "fetch":
        clone = GitPolicyFetcher.repo_clone_path(base, _source(url))
        await cli_clone(origin_url, clone, _source(origin_url), remote="origin", timeout=60)
        repo = pygit2.Repository(str(clone))
        try:
            repo.remotes.set_url("origin", url)
        finally:
            repo.free()
    return GitPolicyFetcher(base, _SCOPE, _source(url))


def _at(records: list[dict[str, Any]], level: str) -> list[str]:
    return [str(r["message"]) for r in records if r["level"].name == level]


def _refused_lines(records: list[dict[str, Any]]) -> list[str]:
    return [m for m in _at(records, "WARNING") if m.startswith("Refused to ")]


@pytest.mark.parametrize("op", ["clone", "fetch"])
@pytest.mark.parametrize(
    ("url", "refusal"),
    [
        (
            f"ssh://git@{_UNRESOLVED}/org/repo.git",
            f"the source's host name {_UNRESOLVED} does not resolve",
        ),
        pytest.param(
            f"https://{_NO_DATA}/repo.git",
            f"the source's host name {_NO_DATA} does not resolve",
            marks=pytest.mark.skipif(
                not hasattr(socket, "EAI_NODATA"), reason="no EAI_NODATA here"
            ),
        ),
        (
            f"https://{_RESOLVED}/repo.git?access_token=tok",
            "the source's URL carries a credential in its query string",
        ),
    ],
    ids=["host does not resolve", "host has no address", "credential in the query"],
)
@pytest.mark.asyncio
@pytest.mark.usefixtures("names")
async def test_a_refused_source_is_one_warning_counted_as_source_refused(
    *, op: str, url: str, refusal: str, git_origin: GitOrigin, tmp_path: Path, emitted: _Counted
) -> None:
    fetcher = await _fetcher_for(op, tmp_path / "base", git_origin.url, url)

    with capture_records() as logs:
        await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert _failures(emitted) == [{"op": op, "reason": "source_refused"}]
    assert _at(logs.emitted, "ERROR") == []
    (refused,) = _refused_lines(logs.deployed)
    assert refused.startswith(f"Refused to {op} {redact_url(url)} for scope {_SCOPE}: ")
    assert refusal in refused
    assert f"{_REFUSED_ENDING} (repo:" in refused
    assert "fatal:" not in refused
    assert "a problem on this server" not in refused
    assert fetcher.clone_source_id in GitPolicyFetcher.source_backoff
    assert GitPolicyFetcher.fetch_failures == {fetcher.clone_source_id: 1}


@pytest.mark.parametrize("op", ["clone", "fetch"])
@pytest.mark.parametrize(
    "url",
    [f"https://{_UNANSWERED}/repo.git", f"ssh://git@{_UNANSWERED}/org/repo.git"],
    ids=["https", "ssh"],
)
@pytest.mark.asyncio
@pytest.mark.usefixtures("names")
async def test_a_lookup_the_resolver_could_not_do_is_an_error_counted_as_local(
    op: str, url: str, git_origin: GitOrigin, tmp_path: Path, emitted: _Counted
) -> None:
    """A lookup the resolver could not do is not a refusal, but an ERROR counted as local.

    The resolver did not answer (EAI_AGAIN), which says nothing of the name:
    the source is not refused. One ERROR naming the host and the resolver's
    error, counted as local, and neither a backoff nor a failure counted
    against the source (repo_fetch_failures), as for the other failures on
    the server's own side: the next sync looks the name up again.
    """
    fetcher = await _fetcher_for(op, tmp_path / "base", git_origin.url, url)

    with capture_records() as logs:
        await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert _failures(emitted) == [{"op": op, "reason": "local"}]
    assert _at(logs.emitted, "WARNING") == []
    (error,) = _at(logs.deployed, "ERROR")
    assert error.startswith(f"Could not {op} {redact_url(url)} for scope {_SCOPE}")
    assert "a problem on this server" in error
    assert _UNANSWERED in error
    assert _RESOLVER_DOWN in error
    assert _REFUSED_ENDING not in error
    assert fetcher.clone_source_id not in GitPolicyFetcher.source_backoff
    assert GitPolicyFetcher.fetch_failures == {}


@pytest.mark.parametrize("op", ["clone", "fetch"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("emitted", "names")
async def test_the_url_in_the_refused_source_line_is_redacted(
    op: str, git_origin: GitOrigin, tmp_path: Path
) -> None:
    password, token = f"pw{uuid.uuid4().hex}", f"tok{uuid.uuid4().hex}"
    url = f"https://deploy:{password}@{_RESOLVED}/repo.git?access_token={token}"
    fetcher = await _fetcher_for(op, tmp_path / "base", git_origin.url, url)

    with capture_records() as logs:
        await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    (refused,) = _refused_lines(logs.emitted)
    assert redact_url(url) in refused
    assert password not in refused
    assert token not in refused


@pytest.mark.parametrize("op", ["clone", "fetch"])
@pytest.mark.asyncio
async def test_a_disk_below_the_floor_is_still_an_error_counted_as_local(
    op: str,
    git_origin: GitOrigin,
    tmp_path: Path,
    emitted: _Counted,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = git_origin.url
    fetcher = await _fetcher_for(op, tmp_path / "base", url, url)
    floor = 1_000_000
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MIN_FREE_BYTES", floor)
    monkeypatch.setattr(git_cli, "free_bytes", lambda _path: floor - 1)

    with capture_records() as logs:
        await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert _failures(emitted) == [{"op": op, "reason": "local"}]
    (error,) = _at(logs.deployed, "ERROR")
    assert error.startswith(f"Could not {op} {redact_url(url)} for scope {_SCOPE}")
    assert "a problem on this server" in error
    assert "SCOPES_GIT_MIN_FREE_BYTES" in error
    assert _refused_lines(logs.emitted) == []
    assert fetcher.clone_source_id not in GitPolicyFetcher.source_backoff
