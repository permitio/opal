"""A scope's source on this server or its link: refused by default.

A source whose host is a loopback address (127.0.0.0/8, ::1), a link-local
one (169.254.0.0/16, the cloud metadata address 169.254.169.254 among
them, fe80::/10), an unspecified one (0.0.0.0/8, ::), one of the cloud
metadata addresses outside those (100.100.100.200, fd00:ec2::254 among
them), Azure's platform address (168.63.129.16), or the name localhost (and
*.localhost) is refused unless
SCOPES_GIT_ALLOW_LOCAL_ADDRESSES is on: PUT /scopes answers 422, and a
stored scope with one is neither cloned nor fetched. Private ranges are
taken. IPv4 addresses are read in every form a resolver takes (127.1,
2130706433, 0x7f000001, 0177.0.0.1) and in an IPv6 address that carries
one (IPv4-mapped, NAT64's 64:ff9b::/96, 6to4, IPv4-compatible), and the
host is read the ways git and the URL parsers read it (a percent-encoded
one, a user before it). POLICY_REPO_URL is not checked at clone and fetch
time.

conftest turns SCOPES_GIT_ALLOW_LOCAL_ADDRESSES on for every test, whose
git servers listen on 127.0.0.1; the tests here turn it off.
"""

import ipaddress
import socket

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import capture_records
from opal_server import git_fetcher
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes import source_url
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.scope_repository import ScopeNotFoundError
from opal_server.scopes.service import ScopesService
from opal_server.scopes.source_url import (
    ScopeSourceRefusedError,
    check_stored_source,
    source_url_refusal,
)

_SETTING = "OPAL_SCOPES_GIT_ALLOW_LOCAL_ADDRESSES"

_LOCAL = [
    "http://localhost/r.git",
    "https://LocalHost./r.git",
    "https://git.localhost/r.git",
    "http://ip6-localhost/r.git",
    "http://127.0.0.1:8080/r.git",
    "http://127.255.1.2/r.git",
    "http://127.1/r.git",
    "http://2130706433/r.git",
    "http://0x7f000001/r.git",
    "http://0177.0.0.1/r.git",
    "http://0.0.0.0/r.git",
    "http://0/r.git",
    "http://[::1]/r.git",
    "http://[::]/r.git",
    "http://[::ffff:127.0.0.1]/r.git",
    "http://[fe80::1]/r.git",
    "http://169.254.169.254/latest/meta-data",
    "http://169.254.0.1/r.git",
    "http://0.1.2.3/r.git",
    "http://0.255.255.255/r.git",
    "http://100.100.100.200/latest/meta-data",
    "http://1684301000/r.git",
    "http://0x646464c8/r.git",
    "http://0144.0144.0144.0310/r.git",
    "http://[::ffff:100.100.100.200]/r.git",
    "http://[fd00:ec2::254]/latest/meta-data",
    "http://[FD00:EC2:0:0:0:0:0:254]/r.git",
    "http://[fd00:0ec2::0254]:8080/r.git",
    "http://[fd00:ec2::23]/v1/credentials",
    "http://[64:ff9b::a9fe:a9fe]/latest/meta-data",
    "http://[64:ff9b::7f00:1]/r.git",
    "http://[2002:a9fe:a9fe::]/r.git",
    "http://[::7f00:1]/r.git",
    "ssh://git@[64:ff9b::7f00:1]/r.git",
    "git@[2002:7f00:1::]:org/r.git",
    "ssh://git@100.100.100.200/r.git",
    "ssh://git@[fd00:ec2::254]:2222/r.git",
    "git@100.100.100.200:org/r.git",
    "git@[fd00:ec2::254]:org/r.git",
    "http://168.63.129.16/r.git",
    "https://[::ffff:168.63.129.16]/r.git",
    "ssh://git@168.63.129.16/r.git",
    "git@168.63.129.16:org/r.git",
    "https://user:token@localhost/r.git",
    "http://%6c%6fcalhost/r.git",
    "ssh://git@127.0.0.1/r.git",
    "ssh://git@[::1]:2222/r.git",
    "ssh://git@[fe80::1%25eth0]/r.git",
    "git+ssh://git@localhost/r.git",
    "git://127.0.0.1/r.git",
    "git@127.0.0.1:org/r.git",
    "git@localhost:org/r.git",
    "git@[::1]:org/r.git",
    "[localhost:2222]:org/r.git",
]
_TAKEN = [
    "https://github.com/org/r.git",
    "git@github.com:org/r.git",
    "http://10.0.0.5/r.git",
    "http://172.16.0.1/r.git",
    "http://192.168.1.2/r.git",
    "http://169.255.0.1/r.git",
    "http://126.255.255.255/r.git",
    "http://[fd00::1]/r.git",
    "http://[fd00:ec2::253]/r.git",
    "http://[fd00:ec2::24]/r.git",
    "http://[64:ff9b::808:808]/r.git",
    "http://[2002:808:808::]/r.git",
    "http://100.100.100.201/r.git",
    "http://168.63.129.15/r.git",
    "http://168.63.129.17/r.git",
    "http://100.64.0.1/r.git",
    "http://1.0.0.1/r.git",
    "http://[2001:db8::1]/r.git",
    "https://localhost.example.com/r.git",
    "https://notlocalhost/r.git",
    "https://127.example.com/r.git",
    "ssh://git@gitlab.internal:2222/r.git",
]


@pytest.fixture(autouse=True)
def _refuse_local_addresses(monkeypatch):
    """The default."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", False)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_SOURCES", False)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOWED_HOSTS", [])


def test_the_setting_is_off_by_default():
    """The declared default, not the conftest's."""
    entry = opal_server_config.entries["SCOPES_GIT_ALLOW_LOCAL_ADDRESSES"]

    assert entry.default is False


@pytest.mark.parametrize("url", _LOCAL)
def test_a_source_on_a_local_address_is_refused_naming_the_setting(url):
    reason = source_url_refusal(url)

    assert reason is not None
    assert f"{_SETTING}=true" in reason
    assert url not in reason
    with pytest.raises(ScopeSourceRefusedError, match=_SETTING):
        check_stored_source(url)


@pytest.fixture
def other_address_resolver(monkeypatch):
    """Every host name resolves to 192.0.2.10, which is not a local address.
    A real resolver may not answer a made-up name at all (systemd-resolved
    answers a single-label one with EAI_AGAIN), which is a lookup that
    failed, not a refusal."""

    def _getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.10", port or 0))]

    monkeypatch.setattr(source_url.socket, "getaddrinfo", _getaddrinfo)


@pytest.mark.parametrize("url", _TAKEN)
def test_a_source_on_another_address_is_taken(url, other_address_resolver):
    assert source_url_refusal(url) is None
    check_stored_source(url)


@pytest.mark.parametrize("url", _LOCAL)
def test_a_local_address_is_taken_with_the_setting_on(url, monkeypatch):
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", True)

    assert source_url_refusal(url) is None


@pytest.mark.parametrize(
    "url",
    [
        "https://repo.example.test/org/r.git",
        "ssh://git@repo.example.test/org/r.git",
        "git@repo.example.test:org/r.git",
    ],
)
def test_a_name_that_resolves_to_azures_platform_address_is_refused(url, monkeypatch):
    """PUT /scopes resolves no name; the check before each clone and fetch
    does, and refuses it there."""

    def _getaddrinfo(host, port, *args, **kwargs):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("168.63.129.16", port or 0))
        ]

    monkeypatch.setattr(source_url.socket, "getaddrinfo", _getaddrinfo)

    assert source_url_refusal(url) is None
    with pytest.raises(ScopeSourceRefusedError, match=_SETTING):
        check_stored_source(url)


def test_the_allowlist_is_checked_as_before(monkeypatch):
    """SCOPES_GIT_ALLOWED_HOSTS keeps its rule: a listed host is still held to
    the local-address rule, and an unlisted one is refused for the list."""
    monkeypatch.setattr(
        opal_server_config, "SCOPES_GIT_ALLOWED_HOSTS", ["localhost", "github.com"]
    )

    assert _SETTING in source_url_refusal("http://localhost/r.git")
    assert source_url_refusal("https://github.com/org/r.git") is None
    assert "OPAL_SCOPES_GIT_ALLOWED_HOSTS" in source_url_refusal(
        "https://gitlab.com/org/r.git"
    )


_IPV4_MAPPED = [
    "http://[::ffff:127.0.0.1]/r.git",
    "http://[::ffff:7f00:1]/r.git",
    "http://[0:0:0:0:0:ffff:127.1.2.3]/r.git",
    "http://[::ffff:169.254.169.254]/latest/meta-data",
    "http://[::ffff:0.0.0.0]/r.git",
    "http://[::ffff:0.1.2.3]/r.git",
    "http://[::ffff:100.100.100.200]/r.git",
    "ssh://git@[::ffff:127.0.0.1]/r.git",
    "git@[::ffff:127.0.0.1]:org/r.git",
]


@pytest.fixture
def stdlib_without_ipv4_mapped_checks(monkeypatch):
    """IPv6Address's is_loopback, is_link_local and is_unspecified as the
    stdlib of Python 3.11.4 to 3.11.9 has them: they do not look at the IPv4
    address an IPv4-mapped one (::ffff:a.b.c.d) holds, so they answer False
    for ::ffff:127.0.0.1. Later releases answer for the IPv4 address."""
    link_local = ipaddress.IPv6Network("fe80::/10")
    for name, check in (
        ("is_loopback", lambda address: address._ip == 1),
        ("is_link_local", lambda address: address in link_local),
        ("is_unspecified", lambda address: address._ip == 0),
    ):
        monkeypatch.setattr(ipaddress.IPv6Address, name, property(check))
    assert not ipaddress.IPv6Address("::ffff:127.0.0.1").is_loopback


@pytest.mark.parametrize("url", _IPV4_MAPPED)
def test_an_ipv4_mapped_address_is_read_as_its_ipv4_address_on_any_python(
    url, stdlib_without_ipv4_mapped_checks
):
    """The source URL check reads an IPv4-mapped address as the IPv4 address it
    holds itself, whatever the stdlib's checks say about it."""
    reason = source_url_refusal(url)

    assert reason is not None and f"{_SETTING}=true" in reason
    with pytest.raises(ScopeSourceRefusedError, match=_SETTING):
        check_stored_source(url)


@pytest.mark.parametrize(
    "url", ["http://[::ffff:10.0.0.5]/r.git", "http://[::ffff:8.8.8.8]/r.git"]
)
def test_an_ipv4_mapped_address_of_another_host_is_taken(
    url, stdlib_without_ipv4_mapped_checks
):
    assert source_url_refusal(url) is None


def test_the_policy_repo_url_is_not_checked_at_clone_time(monkeypatch):
    monkeypatch.setattr(
        opal_server_config, "POLICY_REPO_URL", "http://localhost/policy.git"
    )

    check_stored_source("http://localhost/policy.git")
    assert source_url_refusal("http://localhost/policy.git") is not None


# --- PUT /scopes and a stored scope ----------------------------------------------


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


def _scope(scope_id: str, url: str) -> Scope:
    return Scope(
        scope_id=scope_id,
        policy=GitPolicyScopeSource(
            source_type="git", url=url, branch="master", auth=NoAuthData()
        ),
    )


@pytest.mark.parametrize(
    "url",
    [
        "http://169.254.169.254/latest/meta-data",
        "http://100.100.100.200/latest/meta-data",
        "http://[fd00:ec2::254]/latest/meta-data",
        "http://168.63.129.16/r.git",
        "ssh://git@168.63.129.16/r.git",
        "git@localhost:org/r.git",
    ],
)
def test_put_refuses_a_local_address_and_stores_nothing(url, tmp_path, monkeypatch):
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    store, pubsub = _Scopes(), _PubSub()
    service = ScopesService(base_dir=tmp_path, scopes=store, pubsub_endpoint=pubsub)
    app = FastAPI()
    app.include_router(
        init_scope_router(store, _Authenticator(), pubsub, service), prefix="/scopes"
    )

    response = TestClient(app).put("/scopes", json=_scope("s1", url).model_dump())

    assert response.status_code == 422, response.text
    assert f"{_SETTING}=true" in response.json()["detail"]["error"]
    assert store.scopes == {}
    assert pubsub.published == []


@pytest.mark.asyncio
async def test_a_stored_scope_on_a_local_address_is_not_cloned(
    git_http, make_origin, tmp_path, monkeypatch
):
    """Refused before any git op: no clone, and an ERROR that names the
    setting. With the setting on, the same scope is cloned."""
    for name in ("repos", "repos_last_fetched", "repo_locks", "source_backoff"):
        monkeypatch.setattr(GitPolicyFetcher, name, {})
    make_origin(git_http.root / "repo.git")
    scope = _scope("s1", git_http.url("repo.git"))
    base_dir = tmp_path / "opal"
    service = ScopesService(
        base_dir=base_dir, scopes=_Scopes([scope]), pubsub_endpoint=_PubSub()
    )
    clone = GitPolicyFetcher.repo_clone_path(base_dir, scope.policy)

    with capture_records() as logs:
        await service.sync_scope(scope_id="s1")

    assert not clone.exists()
    assert git_http.requests == []
    errors = [r["message"] for r in logs.emitted if r["level"].name == "ERROR"]
    assert any(_SETTING in e for e in errors), errors

    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", True)
    GitPolicyFetcher.source_backoff.clear()
    git_fetcher.GitPolicyFetcher.repos_last_fetched.clear()
    await service.sync_scope(scope_id="s1")
    assert clone.exists()
