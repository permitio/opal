"""A scope's source on a private network, or another address of this server: refused by default.

A source whose host is on a private network address (10.0.0.0/8,
172.16.0.0/12, 192.168.0.0/16, 100.64.0.0/10, fc00::/7) or on another that the
internet does not route (opal_common.local_addresses.is_private_address), or on
an address of this server's own, is refused unless
SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES is on or SCOPES_GIT_ALLOWED_HOSTS lists its
host. PUT /scopes answers 422 for a URL
that names such an address and looks no name up; a host name is looked up
before each clone and fetch, and refused when any of its addresses is one.
POLICY_REPO_URL is not checked at clone and fetch time. A refused redirect is
in git_source_redirect_test, and a stored scope that is no longer served in
scope_policy_refused_source_test.

A clone made before its source was refused is still served, without updates,
when the URL names no refused address. The first full sync pass of a start
logs one ERROR with how many stored scopes are refused for this, those
included, which names none of them.

conftest turns SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES on for every test; the tests
here turn it off.
"""

import errno
import ipaddress
import re
import socket
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any, Never, cast

import opal_server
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
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes import source_url
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.scope_repository import ScopeRepository
from opal_server.scopes.service import ScopesService
from opal_server.scopes.source_url import (
    PrivateAddressRefusedError,
    ResolvedHosts,
    ScopeSourceRefusedError,
    check_stored_source,
    connect_address,
    pinned_http_addresses,
    source_url_refusal,
)
from opal_server.tests.conftest import GitHttpServer, GitOrigin, require_in_checkout
from opal_server.tests.git_clone import fresh_fetcher_state
from opal_server.tests.scope_fakes import DisabledAuthenticator as _Authenticator
from opal_server.tests.scope_fakes import RecordingPubSub as _PubSub
from opal_server.tests.scope_fakes import WritableScopeStore as _Scopes

_SETTING = "OPAL_SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES"
_HOSTS_SETTING = "OPAL_SCOPES_GIT_ALLOWED_HOSTS"
_LOCAL_SETTING = "OPAL_SCOPES_GIT_ALLOW_LOCAL_ADDRESSES"
# A public address, which the tests that need one make this server's own. Nothing
# connects to it, or to the others here: a documentation address would be refused.
_PUBLIC = "8.8.8.8"
_NAME = "repo.example.test"
_real_getaddrinfo = socket.getaddrinfo

_PRIVATE = [
    "http://10.0.0.5/r.git",
    "https://10.255.255.255:8443/r.git",
    "https://172.16.0.1/r.git",
    "https://172.31.255.255/r.git",
    "https://192.168.1.2/r.git",
    "https://100.64.0.1/r.git",
    "https://100.127.255.255/r.git",
    "https://240.0.0.1/r.git",
    "https://[fd00::1]/r.git",
    "https://[fc00::1]:8443/r.git",
    "https://[fec0::1]/r.git",
    "https://[64:ff9b:1::a00:5]/r.git",
    # Others that the internet does not route.
    "https://192.0.0.192/r.git",
    "https://192.0.2.10/r.git",
    "https://192.88.99.1/r.git",
    "https://198.18.0.5/r.git",
    "https://198.51.100.7/r.git",
    "https://203.0.113.5/r.git",
    "https://[2001:db8::1]/r.git",
    "https://[3fff::1]/r.git",
    "https://[5f00::1]/r.git",
    # Multicast.
    "https://224.0.0.1/r.git",
    "https://[ff02::1]/r.git",
    # An IPv4 address in another of its forms.
    "http://10.5/r.git",
    "http://167772165/r.git",
    "http://0x0a000005/r.git",
    "http://%31%30.0.0.5/r.git",
    # A private IPv4 address in an IPv6 one that carries it.
    "http://[::ffff:10.0.0.5]/r.git",
    "http://[::ffff:c0a8:102]/r.git",
    "http://[::ffff:0:10.0.0.5]/r.git",
    "http://[64:ff9b::a00:5]/r.git",
    "http://[2002:a00:5::]/r.git",
    "ssh://git@10.0.0.5/r.git",
    "ssh://git@[fd00::1]:2222/r.git",
    "git+ssh://git@192.168.1.2/r.git",
    "git@10.0.0.5:org/r.git",
    "10.0.0.5:org/r.git",
    "git@[fd00::1]:org/r.git",
    "git@[::ffff:10.0.0.5]:org/r.git",
    "git://10.0.0.5/r.git",
]
_TAKEN = [
    "https://github.com/org/r.git",
    "git@github.com:org/r.git",
    "https://9.255.255.255/r.git",
    "https://11.0.0.1/r.git",
    "https://172.15.255.255/r.git",
    "https://172.32.0.1/r.git",
    "https://192.167.255.255/r.git",
    "https://192.169.0.1/r.git",
    "https://100.63.255.255/r.git",
    "https://100.128.0.1/r.git",
    "https://[2001:4860:4860::8888]/r.git",
    "https://[::ffff:8.8.8.8]/r.git",
    "ssh://git@8.8.8.8/r.git",
    # Names, not addresses.
    "https://10.example.com/r.git",
    "https://10.0.0.5.example.com/r.git",
]
# One source of each kind git connects for, on a host name.
_ON_A_NAME = [
    f"https://{_NAME}/org/r.git",
    f"ssh://git@{_NAME}/org/r.git",
    f"git@{_NAME}:org/r.git",
    f"git://{_NAME}/org/r.git",
]

type _AddressInfo = Sequence[
    tuple[socket.AddressFamily, socket.SocketKind, int, str, tuple[str | int | bytes, ...]]
]


@pytest.fixture(autouse=True)
def _defaults(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The defaults, and no fetcher state from another test."""
    fresh_fetcher_state(monkeypatch)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", False)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES", False)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOWED_HOSTS", [])
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", "")
    monkeypatch.setattr(git_fetcher, "_source_lookups", None)
    yield
    git_fetcher._source_lookups = None


@pytest.fixture(autouse=True)
def names(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """What each name resolves to: the test's answers, else a public address.

    An address is answered as the system answers it.
    """
    answers: dict[str, list[str]] = {}

    def _getaddrinfo(host: str, port: int | None, *args: Any, **kwargs: Any) -> _AddressInfo:
        if not host.endswith((".test", ".com")):
            return _real_getaddrinfo(host, port, *args, **kwargs)
        return [
            (
                socket.AF_INET6 if ":" in address else socket.AF_INET,
                socket.SOCK_STREAM,
                6,
                "",
                (address, port or 0),
            )
            for address in answers.get(host, ["8.8.4.4"])
        ]

    monkeypatch.setattr(source_url.socket, "getaddrinfo", _getaddrinfo)
    return answers


def test_the_setting_is_off_by_default() -> None:
    """The declared default, not the conftest's."""
    entry = opal_server_config.entries["SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES"]

    assert entry.default is False


# --- a URL that names an address -------------------------------------------------


@pytest.mark.parametrize("url", _PRIVATE)
def test_a_source_on_a_private_address_is_refused_naming_the_settings(url: str) -> None:
    reason = source_url_refusal(url)

    assert reason is not None
    assert f"{_SETTING}=true" in reason
    assert _HOSTS_SETTING in reason
    assert "every other host is then refused, and no redirect is followed" in reason
    assert _LOCAL_SETTING not in reason
    assert url not in reason
    with pytest.raises(PrivateAddressRefusedError, match=_SETTING):
        check_stored_source(url)


@pytest.mark.parametrize("url", _TAKEN)
def test_a_source_on_a_public_address_is_taken(url: str) -> None:
    assert source_url_refusal(url) is None
    check_stored_source(url)


@pytest.mark.parametrize("url", _PRIVATE)
def test_a_private_address_is_taken_with_the_setting_on(
    url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES", True)

    assert source_url_refusal(url) is None
    check_stored_source(url)


# The ranges refused, of IPv4 and of IPv6's 2000::/3, outside which every one is.
_RANGES = {
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "100.64.0.0/10",
    "192.0.0.0/24",
    "192.0.2.0/24",
    "192.88.99.0/24",
    "198.18.0.0/15",
    "198.51.100.0/24",
    "203.0.113.0/24",
    "224.0.0.0/4",
    "240.0.0.0/4",
    "2001::/23",
    "2001:db8::/32",
    "3fff::/20",
}
_RANGES_OUTSIDE = {"fc00::/7", "fec0::/10", "64:ff9b:1::/48"}
_DOCS = Path(opal_server.__file__).parents[3] / "documentation" / "docs"


@pytest.mark.parametrize("network", sorted(_RANGES | _RANGES_OUTSIDE))
def test_the_first_and_last_address_of_each_range_are_refused(network: str) -> None:
    addresses = ipaddress.ip_network(network)

    for address in (addresses[0], addresses[-1]):
        host = f"[{address}]" if address.version == 6 else str(address)
        assert source_url_refusal(f"https://{host}/r.git") is not None


@pytest.mark.parametrize(
    ("page", "start"),
    [
        (
            "getting-started/configuration.mdx",
            "Whether a scope's policy source may be on a private",
        ),
        ("overview/scopes.md", "A remote source on a private network address is refused"),
        ("release-updates.mdx", "| `scope-private-source-refused` |"),
    ],
)
def test_the_documentation_names_the_ranges_refused(page: str, start: str) -> None:
    """In the paragraph or the table row that starts with ``start``."""
    path = _DOCS / page
    require_in_checkout(path)
    _, found, rest = path.read_text(encoding="utf-8").partition(f"\n{start}")

    assert found, f"{page} has no text that starts with {start!r}"
    paragraph = rest.partition("\n\n")[0].partition("\n|")[0]
    assert _ranges_named(paragraph) == _RANGES | _RANGES_OUTSIDE | {"2000::/3"}


def test_the_setting_s_description_names_the_ranges_refused() -> None:
    description = opal_server_config.entries["SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES"].description

    assert description is not None
    assert _ranges_named(description) == _RANGES | _RANGES_OUTSIDE | {"2000::/3"}


def _ranges_named(text: str) -> set[str]:
    return set(re.findall(r"[0-9a-f]+[.:][0-9a-f.:]*/[0-9]+", text))


def test_a_private_address_in_the_allowed_hosts_is_taken(monkeypatch: pytest.MonkeyPatch) -> None:
    """The listed one alone: another is refused for the list."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOWED_HOSTS", ["10.0.0.5", "fd00::1"])

    for url in ("http://10.0.0.5/r.git", "git@10.0.0.5:org/r.git", "https://[fd00::1]/r.git"):
        assert source_url_refusal(url) is None
        check_stored_source(url)
    unlisted = source_url_refusal("http://10.0.0.6/r.git")
    assert unlisted is not None
    assert _HOSTS_SETTING in unlisted


def test_the_allowed_hosts_do_not_lift_the_local_address_rule(
    names: dict[str, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOWED_HOSTS", [_NAME])
    names[_NAME] = ["10.0.0.5", "169.254.169.254"]

    with pytest.raises(ScopeSourceRefusedError, match=_LOCAL_SETTING):
        check_stored_source(f"https://{_NAME}/org/r.git")


@pytest.mark.parametrize("host", ["127.0.0.1", "169.254.169.254", "[fd00:ec2::254]"])
def test_a_local_address_is_the_local_setting_s_to_decide(
    host: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not this setting's, also for one in a private range, or one a socket here can bind to."""
    url = f"http://{host}/r.git"
    refused = source_url_refusal(url)
    assert refused is not None
    assert _LOCAL_SETTING in refused

    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", True)
    assert source_url_refusal(url) is None


def test_the_policy_repo_url_is_not_checked_at_clone_time(
    names: dict[str, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    names[_NAME] = ["10.0.0.5"]
    for url in ("http://10.0.0.5/policy.git", f"git@{_NAME}:org/policy.git"):
        monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", url)

        assert check_stored_source(url) == ResolvedHosts()


def test_git_connects_to_the_address_checked_where_a_redirect_leads_to_the_policy_repo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Not to what its name resolves to by then, as for a source that names it."""
    url = f"http://{_NAME}/policy.git"
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", url)

    checked = check_stored_source(url, redirected=True)

    assert pinned_http_addresses(url, checked) == (_NAME, 80, ["8.8.4.4"])
    assert pinned_http_addresses(url, check_stored_source(url)) is None


# --- this server's own addresses -------------------------------------------------


def test_a_public_address_of_this_server_s_own_is_refused(
    names: dict[str, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(source_url, "is_own_address", lambda address: address == _PUBLIC)
    names[_NAME] = [_PUBLIC]

    refused = source_url_refusal(f"https://{_PUBLIC}/r.git")
    assert refused is not None
    assert f"{_SETTING}=true" in refused
    with pytest.raises(PrivateAddressRefusedError, match=_SETTING):
        check_stored_source(f"https://{_NAME}/r.git")
    assert source_url_refusal("https://8.8.4.4/r.git") is None

    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES", True)
    assert source_url_refusal(f"https://{_PUBLIC}/r.git") is None


def test_where_a_socket_binds_to_any_address_none_counts_as_the_server_s_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Linux's ip_nonlocal_bind: else every source would be refused. The ranges still count."""
    monkeypatch.setattr(source_url, "is_own_address", lambda _address: True)

    assert source_url_refusal(f"https://{_PUBLIC}/r.git") is None
    assert source_url_refusal("https://[2001:4860:4860::8844]/r.git") is None
    assert source_url_refusal("https://10.0.0.5/r.git") is not None


@pytest.mark.parametrize("address", ["224.0.0.1", "ff02::1"])
def test_a_multicast_address_is_refused_before_a_socket_is_bound_to_it(
    address: str, names: dict[str, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation: it goes on to the bind, which fails with EINVAL for ff02::1 on Linux (a 500)."""

    def _invalid(_address: str) -> Never:
        raise OSError(errno.EINVAL, "Invalid argument")

    monkeypatch.setattr(source_url, "is_own_address", _invalid)
    names[_NAME] = [address]
    host = f"[{address}]" if ":" in address else address

    assert source_url_refusal(f"https://{host}/r.git") is not None
    with pytest.raises(PrivateAddressRefusedError, match=_SETTING):
        check_stored_source(f"https://{_NAME}/r.git")


def test_an_address_that_cannot_be_told_from_the_server_s_own_is_not_fetched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _no_sockets(_address: str) -> Never:
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(source_url, "is_own_address", _no_sockets)

    with pytest.raises(OSError, match="Too many open files"):
        check_stored_source(f"https://{_NAME}/r.git")


# --- a host name that resolves to one --------------------------------------------


@pytest.mark.parametrize(
    "addresses",
    [
        ["10.0.0.5"],
        ["100.64.0.1"],
        ["fd00::1"],
        ["::ffff:192.168.1.2"],
        # One private address among public ones, wherever it is.
        ["172.16.0.1", "8.8.8.8"],
        ["8.8.8.8", "2001:4860:4860::8888", "192.168.1.2"],
        ["ff02::1"],
    ],
)
@pytest.mark.parametrize("url", _ON_A_NAME)
def test_a_name_that_resolves_to_a_private_address_is_refused(
    url: str, addresses: list[str], names: dict[str, list[str]]
) -> None:
    names[_NAME] = addresses

    assert source_url_refusal(url) is None  # no name is looked up for PUT
    with pytest.raises(PrivateAddressRefusedError, match=f"resolves to .*{_SETTING}=true"):
        check_stored_source(url)


@pytest.mark.parametrize("url", _ON_A_NAME)
@pytest.mark.parametrize("allowed_by", ["the setting", "the allowed hosts"])
def test_a_name_that_resolves_to_a_private_address_is_taken_when_allowed(
    url: str, allowed_by: str, names: dict[str, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Git is given the address checked, as for any other name."""
    names[_NAME] = ["10.0.0.5"]
    if allowed_by == "the setting":
        monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES", True)
    else:
        monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOWED_HOSTS", [_NAME])

    resolved = check_stored_source(url)

    assert resolved.addresses == {_NAME: ("10.0.0.5",)}
    pinned = pinned_http_addresses(url, resolved) or connect_address(url, resolved)
    assert pinned is not None
    assert pinned[0] == _NAME
    assert pinned[2] in ("10.0.0.5", ["10.0.0.5"])


@pytest.mark.parametrize("url", _ON_A_NAME)
def test_with_local_addresses_allowed_a_private_one_is_still_looked_up_and_pinned(
    url: str, names: dict[str, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each of the two settings decides its own addresses."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", True)
    names[_NAME] = ["127.0.0.1"]

    resolved = check_stored_source(url)

    assert resolved.addresses == {_NAME: ("127.0.0.1",)}
    assert pinned_http_addresses(url, resolved) or connect_address(url, resolved)

    names[_NAME] = ["127.0.0.1", "10.0.0.5"]
    with pytest.raises(PrivateAddressRefusedError, match=_SETTING):
        check_stored_source(url)


@pytest.mark.parametrize("url", _ON_A_NAME)
def test_with_both_settings_on_no_name_is_looked_up(
    url: str, names: dict[str, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", True)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES", True)
    names[_NAME] = ["10.0.0.5"]

    assert check_stored_source(url) == ResolvedHosts()
    assert pinned_http_addresses(url) is None
    assert connect_address(url) is None


# --- PUT /scopes and the stored scopes ---------------------------------------------


def _scope(scope_id: str, url: str, *, poll: bool = False) -> Scope:
    return Scope(
        scope_id=scope_id,
        policy=GitPolicyScopeSource(
            source_type="git", url=url, branch="master", auth=NoAuthData(), poll_updates=poll
        ),
    )


def _service(base_dir: Path, store: _Scopes) -> ScopesService:
    return ScopesService(
        base_dir=base_dir,
        scopes=cast(ScopeRepository, store),
        pubsub_endpoint=cast(PubSubEndpoint, _PubSub()),
    )


def _client(base_dir: Path, store: _Scopes) -> TestClient:
    app = FastAPI()
    app.include_router(
        init_scope_router(
            cast(ScopeRepository, store),
            cast(JWTAuthenticator, _Authenticator()),
            cast(PubSubEndpoint, _PubSub()),
            _service(base_dir, store),
        ),
        prefix="/scopes",
    )
    return TestClient(app)


def _errors(logs: CapturedRecords) -> list[str]:
    return [r["message"] for r in logs.emitted if r["level"].name == "ERROR"]


def _counts(logs: CapturedRecords) -> list[str]:
    """The lines that count the stored scopes refused."""
    return [e for e in _errors(logs) if "stored scopes are not cloned" in e]


@pytest.mark.parametrize(
    "url",
    [
        "http://10.0.0.5/r.git",
        "https://172.16.0.1/r.git",
        "ssh://git@192.168.1.2/r.git",
        "git@100.64.0.1:org/r.git",
        "https://[fd00::1]/r.git",
        "https://[::ffff:10.0.0.5]/r.git",
    ],
)
def test_put_refuses_a_private_address_and_stores_nothing(
    url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the setting on, the same scope is stored."""
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    store = _Scopes()
    http = _client(tmp_path, store)
    body = _scope("s1", url).model_dump()

    response = http.put("/scopes", json=body)

    assert response.status_code == 422, response.text
    assert f"{_SETTING}=true" in response.json()["detail"]["error"]
    assert store.scopes == {}

    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES", True)
    response = http.put("/scopes", json=body)
    assert response.status_code == 201, response.text
    assert list(store.scopes) == ["s1"]


@pytest.mark.asyncio
async def test_the_start_s_first_pass_counts_the_refused_scopes_once(
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    names: dict[str, list[str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every scope on a refused source, also two on one source, and no scope that is taken.

    The line names the settings, and no scope, host or credential.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", True)
    make_origin(git_http.root / "repo.git")
    names["inside.example.test"] = ["10.1.2.3"]
    refused = [
        _scope("tenant-one", "http://10.0.0.5/r.git"),
        _scope("tenant-two", "http://10.0.0.5/r.git"),
        _scope("tenant-three", "https://alice:the-password@192.168.1.2/r.git"),
        _scope("tenant-four", "git@inside.example.test:org/r.git"),
    ]
    served = _scope("tenant-five", git_http.url("repo.git"))
    service = _service(tmp_path / "opal", _Scopes([*refused, served]))

    with capture_records() as logs:
        await service.sync_scopes(run_due_repacks=False)
        GitPolicyFetcher.source_backoff.clear()
        await service.sync_scopes(run_due_repacks=False)

    [count] = _counts(logs)
    assert count.startswith("4 of 5 stored scopes ")
    assert f"{_SETTING}=true" in count
    assert _HOSTS_SETTING in count
    for hidden in ("tenant-", "10.0.0.5", "192.168.1.2", "inside.example", "the-password"):
        assert hidden not in count
    assert all("the-password" not in r["message"] for r in logs.emitted)
    clones = [GitPolicyFetcher.repo_clone_path(tmp_path / "opal", s.policy) for s in refused]
    assert not any(clone.exists() for clone in clones)
    assert GitPolicyFetcher.repo_clone_path(tmp_path / "opal", served.policy).exists()


@pytest.mark.parametrize("backoff_base", [0.0, 60.0], ids=["backoff off", "backoff on"])
@pytest.mark.asyncio
async def test_a_clone_still_served_without_updates_is_in_the_start_count(
    *,
    backoff_base: float,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    names: dict[str, list[str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A name that resolves to a private address since the clone was made.

    With the backoff on, the sync before the pass, such as one a policy
    request asked for, leaves the source in it, so the pass skips the source
    and counts it all the same.
    """
    base_dir = tmp_path / "opal"
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(base_dir))
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", True)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_BACKOFF_BASE_SECONDS", backoff_base)
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS", 0.0)
    origin = make_origin(git_http.root / "repo.git")
    names[_NAME] = ["127.0.0.1"]
    store = _Scopes([_scope("s1", f"http://{_NAME}:{git_http.server_address[1]}/repo.git")])
    service = _service(base_dir, store)
    await service.sync_scope(scope_id="s1")
    names[_NAME] = ["10.0.0.5"]
    origin.commit("master", {"new.rego": "package new\n"})

    with capture_records() as logs:
        await service.sync_scope(scope_id="s1", force_fetch=True)
        await service.sync_scopes(run_due_repacks=False)

    assert [c.split(" stored")[0] for c in _counts(logs)] == ["1 of 1"]
    refusals = [e for e in _errors(logs) if e.startswith("Could not fetch ")]
    assert refusals
    assert all("scope s1" in e and f"{_SETTING}=true" in e for e in refusals)
    response = _client(base_dir, store).get("/scopes/s1/policy")
    assert response.status_code == 200, response.text
    assert [m["path"] for m in response.json()["policy_modules"]] == ["policy.rego"]


@pytest.mark.asyncio
async def test_a_source_that_is_fetched_again_is_no_longer_counted(
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    names: dict[str, list[str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refused by a sync before the start's first pass, which then fetches it."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", True)
    make_origin(git_http.root / "repo.git")
    names[_NAME] = ["10.0.0.5"]
    store = _Scopes([_scope("s1", f"http://{_NAME}:{git_http.server_address[1]}/repo.git")])
    service = _service(tmp_path / "opal", store)
    await service.sync_scope(scope_id="s1")
    names[_NAME] = ["127.0.0.1"]
    GitPolicyFetcher.source_backoff.clear()

    with capture_records() as logs:
        await service.sync_scopes(run_due_repacks=False)

    assert _counts(logs) == []
    assert GitPolicyFetcher.repo_clone_path(tmp_path / "opal", store.scopes["s1"].policy).exists()


@pytest.mark.asyncio
async def test_a_start_that_refuses_no_source_for_this_counts_none(tmp_path: Path) -> None:
    """A source refused for another reason, which the setting would not allow, is not counted."""
    service = _service(tmp_path, _Scopes([_scope("s1", "http://169.254.169.254/r.git")]))

    with capture_records() as logs:
        await service.sync_scopes(run_due_repacks=False)

    assert any(_LOCAL_SETTING in e for e in _errors(logs))
    assert _counts(logs) == []


@pytest.mark.asyncio
async def test_a_poll_s_pass_leaves_the_count_to_a_pass_over_every_scope(tmp_path: Path) -> None:
    store = _Scopes(
        [
            _scope("polled", "http://10.0.0.5/r.git", poll=True),
            _scope("not-polled", "http://10.0.0.6/r.git"),
        ]
    )
    service = _service(tmp_path, store)

    with capture_records() as polled:
        await service.sync_scopes(only_poll_updates=True, run_due_repacks=False)
    with capture_records() as full:
        await service.sync_scopes(run_due_repacks=False)

    assert _counts(polled) == []
    assert [c.split(" stored")[0] for c in _counts(full)] == ["2 of 2"]
