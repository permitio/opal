"""A scope source whose host name resolves to a local address.

PUT /scopes resolves no name. Before each clone and fetch of a stored
scope, with either backend, the source's host name is resolved, and a
name that resolves to a loopback, link-local, unspecified or cloud
metadata address is refused as such an address is, unless
SCOPES_GIT_ALLOW_LOCAL_ADDRESSES is on. With the git command line, an
http(s) source is then fetched from the addresses that were checked
(git's http.curloptResolve), not from what the name resolves to by the
time git connects. libgit2 and ssh resolve the name again themselves.
"""

import socket
import subprocess

import pytest
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_server import git_cli
from opal_server.config import opal_server_config
from opal_server.scopes import source_url
from opal_server.scopes.source_url import ScopeSourceRefusedError, check_stored_source

_SETTING = "OPAL_SCOPES_GIT_ALLOW_LOCAL_ADDRESSES"


@pytest.fixture(autouse=True)
def _refuse_local_addresses(monkeypatch):
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", False)


@pytest.fixture
def resolver(monkeypatch):
    """Names resolve to what the test says; any other name does not resolve."""
    answers = {}
    asked = []

    def _getaddrinfo(host, port, *args, **kwargs):
        asked.append(host)
        if host not in answers:
            raise socket.gaierror(socket.EAI_NONAME, "unknown name")
        return [
            (
                socket.AF_INET6 if ":" in address else socket.AF_INET,
                socket.SOCK_STREAM,
                6,
                "",
                (address, port or 0),
            )
            for address in answers[host]
        ]

    monkeypatch.setattr(source_url.socket, "getaddrinfo", _getaddrinfo)
    return answers, asked


@pytest.mark.parametrize(
    "addresses",
    [
        ["127.0.0.1"],
        ["169.254.169.254"],
        ["100.100.100.200"],
        ["fd00:ec2::254"],
        ["::1"],
        ["10.0.0.5", "127.0.0.1"],
    ],
)
@pytest.mark.parametrize(
    "url",
    [
        "https://repo.example.test/org/r.git",
        "ssh://git@repo.example.test/org/r.git",
        "git@repo.example.test:org/r.git",
    ],
)
def test_a_name_that_resolves_to_a_local_address_is_refused(url, addresses, resolver):
    answers, _ = resolver
    answers["repo.example.test"] = addresses

    with pytest.raises(ScopeSourceRefusedError, match=_SETTING):
        check_stored_source(url)


@pytest.mark.parametrize("addresses", [["10.0.0.5"], ["93.184.216.34", "2001:db8::1"]])
def test_a_name_that_resolves_elsewhere_is_taken(addresses, resolver):
    answers, _ = resolver
    answers["repo.example.test"] = addresses

    check_stored_source("https://repo.example.test/org/r.git")


def test_a_name_that_does_not_resolve_is_left_to_git(resolver):
    check_stored_source("https://nowhere.example.test/org/r.git")


def test_with_the_setting_on_no_name_is_resolved(resolver, monkeypatch):
    answers, asked = resolver
    answers["repo.example.test"] = ["127.0.0.1"]
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", True)

    check_stored_source("https://repo.example.test/org/r.git")

    assert asked == []


def test_the_policy_repo_url_is_not_resolved(resolver, monkeypatch):
    answers, asked = resolver
    answers["repo.example.test"] = ["127.0.0.1"]
    monkeypatch.setattr(
        opal_server_config, "POLICY_REPO_URL", "https://repo.example.test/p.git"
    )

    check_stored_source("https://repo.example.test/p.git")

    assert asked == []


def _source(url: str) -> GitPolicyScopeSource:
    return GitPolicyScopeSource(
        source_type="git", url=url, branch="master", auth=NoAuthData()
    )


def _config(env) -> dict:
    count = int(env["GIT_CONFIG_COUNT"])
    pairs = [
        (env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"]) for i in range(count)
    ]
    return pairs


@pytest.mark.parametrize(
    "url, port",
    [
        ("https://repo.example.test/org/r.git", 443),
        ("http://repo.example.test/org/r.git", 80),
        ("https://Repo.Example.Test:8443/org/r.git", 8443),
    ],
)
def test_git_fetches_an_http_source_from_the_addresses_checked(
    url, port, resolver, tmp_path
):
    answers, _ = resolver
    answers["repo.example.test"] = ["93.184.216.34", "2001:db8::1"]
    source = _source(url)

    with git_cli._git_env(
        source,
        git_cli._remote_for_git(url, source),
        tmp_path / "clone",
        git_cli.pinned_resolve(url),
    ) as (env, _):
        pairs = _config(env)

    assert (
        "http.curloptResolve",
        f"repo.example.test:{port}:93.184.216.34,[2001:db8::1]",
    ) in pairs


def test_git_is_given_no_addresses_with_the_setting_on(resolver, monkeypatch, tmp_path):
    answers, asked = resolver
    answers["repo.example.test"] = ["93.184.216.34"]
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", True)
    url = "https://repo.example.test/org/r.git"
    source = _source(url)

    with git_cli._git_env(
        source,
        git_cli._remote_for_git(url, source),
        tmp_path / "clone",
        git_cli.pinned_resolve(url),
    ) as (env, _):
        pairs = _config(env)

    assert [k for k, _ in pairs if k == "http.curloptResolve"] == []
    assert asked == []


@pytest.mark.asyncio
async def test_git_refuses_an_http_source_whose_name_resolves_to_a_local_address_now(
    resolver, tmp_path, git_origin
):
    """The name was checked before the op, and resolves to a local address by
    the time the op sets git up: refused, before git runs, and the clone's
    lock released."""
    answers, _ = resolver
    answers["repo.example.test"] = ["127.0.0.1"]
    url = "https://repo.example.test/org/r.git"
    source = _source(url)

    with pytest.raises(git_cli.GitCliRefusedSourceError, match=_SETTING):
        await git_cli.cli_clone(
            url, tmp_path / "clone", source, remote="origin", timeout=30
        )

    assert not (tmp_path / "clone").exists()
    fd = git_cli.take_clone_lock(tmp_path / "clone")
    assert fd is not None
    git_cli.drop_clone_lock(fd)


def test_the_git_on_path_connects_where_curlopt_resolve_says(
    git_http, make_origin, tmp_path
):
    """What the pin relies on: git takes http.curloptResolve (2.37 and later)."""
    make_origin(git_http.root / "repo.git")
    port = git_http.server_address[1]
    done = subprocess.run(
        [
            "git",
            "-c",
            f"http.curloptResolve=pinned.invalid:{port}:127.0.0.1",
            "ls-remote",
            f"http://pinned.invalid:{port}/repo.git",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert done.returncode == 0, done.stderr
    assert "refs/heads/master" in done.stdout


def _git_of_version(tmp_path, monkeypatch, version: str) -> None:
    """A git first on PATH that says it is ``version``."""
    shims = tmp_path / f"git-{version}"
    shims.mkdir()
    (shims / "git").write_text(f"#!/bin/sh\necho 'git version {version}'\n")
    (shims / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shims}:{__import__('os').environ['PATH']}")
    monkeypatch.setattr(git_cli, "_pin_warned", False)


def _warnings(logs):
    return [r["message"] for r in logs.emitted if r["level"].name == "WARNING"]


@pytest.mark.parametrize("version, pins", [("2.36.6", False), ("2.37.0", True)])
def test_only_a_git_that_takes_curlopt_resolve_is_given_the_addresses(
    version, pins, resolver, tmp_path, monkeypatch
):
    """Git before 2.37 takes http.curloptResolve and ignores it: the addresses
    are not given to it, and a WARNING says, once, that its own resolution is
    not checked."""
    from opal_common.tests.log_capture import capture_records

    answers, _ = resolver
    answers["repo.example.test"] = ["93.184.216.34"]
    _git_of_version(tmp_path, monkeypatch, version)
    url = "https://repo.example.test/org/r.git"

    with capture_records() as logs:
        first = git_cli.pinned_resolve(url)
        second = git_cli.pinned_resolve(url)

    if pins:
        assert first == second == ("repo.example.test", 443, ["93.184.216.34"])
        assert [w for w in _warnings(logs) if "2.37" in w] == []
    else:
        assert first is None and second is None
        warned = [w for w in _warnings(logs) if "2.37" in w]
        assert len(warned) == 1 and version in warned[0], _warnings(logs)


@pytest.mark.parametrize("allow", [False, True])
def test_a_scopes_server_with_a_git_that_cannot_pin_warns_at_start(
    allow, tmp_path, monkeypatch
):
    from opal_common.tests.log_capture import capture_records

    _git_of_version(tmp_path, monkeypatch, "2.34.1")
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_WITH_CLI", False)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", allow)

    with capture_records() as logs:
        git_cli.validate_git_cli_settings()

    warned = [w for w in _warnings(logs) if "2.37" in w]
    assert len(warned) == (0 if allow else 1), _warnings(logs)
