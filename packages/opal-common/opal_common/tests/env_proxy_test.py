"""The proxy ``env_proxy`` gives a request sent without aiohttp's ``trust_env``.

It is the proxy, with the credentials, that ``trust_env`` would use: from HTTP_PROXY, HTTPS_PROXY
and NO_PROXY, with credentials from the proxy's URL or else from the netrc file for the proxy's
host. Nothing the netrc file holds for the requested URL's own host is used.
"""

from pathlib import Path

import pytest
from opal_common.http_utils import env_proxy
from yarl import URL

PROXY = URL("http://proxy.example.invalid:3128")
TARGET = "http://data.example.invalid/data"


@pytest.fixture(autouse=True)
def netrc(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """An empty netrc file, and no proxy in the environment."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    path = tmp_path / "netrc"
    path.write_text("")
    path.chmod(0o600)
    monkeypatch.setenv("NETRC", str(path))
    return path


def test_a_proxy_without_credentials_is_given_as_it_is(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTP_PROXY", str(PROXY))

    assert env_proxy(TARGET) == PROXY
    assert env_proxy(URL(TARGET)) == PROXY


@pytest.mark.parametrize(
    ("login", "password"),
    [("proxy-user", "proxy-password"), ("a@b c", "p%41:/@ss"), ("proxy-user", "")],
    ids=["plain", "characters-a-url-encodes", "empty-password"],
)
def test_the_proxy_url_s_credentials_stay_in_it(
    monkeypatch: pytest.MonkeyPatch, login: str, password: str
) -> None:
    monkeypatch.setenv("HTTP_PROXY", str(PROXY.with_user(login).with_password(password)))

    proxy = env_proxy(TARGET)

    assert proxy is not None
    assert (proxy.with_user(None), proxy.user, proxy.password) == (PROXY, login, password)


def test_the_proxy_takes_its_credentials_from_netrc(
    monkeypatch: pytest.MonkeyPatch, netrc: Path
) -> None:
    netrc.write_text(f"machine {PROXY.host} login netrc-user password netrc-password\n")
    monkeypatch.setenv("HTTP_PROXY", str(PROXY))

    assert env_proxy(TARGET) == PROXY.with_user("netrc-user").with_password("netrc-password")


def test_the_proxy_url_s_credentials_win_over_netrc(
    monkeypatch: pytest.MonkeyPatch, netrc: Path
) -> None:
    netrc.write_text(f"machine {PROXY.host} login netrc-user password netrc-password\n")
    in_url = PROXY.with_user("url-user").with_password("url-password")
    monkeypatch.setenv("HTTP_PROXY", str(in_url))

    assert env_proxy(TARGET) == in_url


def test_no_netrc_credentials_of_the_requested_host_are_used(
    monkeypatch: pytest.MonkeyPatch, netrc: Path
) -> None:
    netrc.write_text("machine data.example.invalid login netrc-user password netrc-password\n")
    monkeypatch.setenv("HTTP_PROXY", str(PROXY))

    assert env_proxy(TARGET) == PROXY


def test_a_host_no_proxy_names_goes_direct(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTP_PROXY", str(PROXY))
    monkeypatch.setenv("NO_PROXY", "data.example.invalid")

    assert env_proxy(TARGET) is None


def test_the_proxy_is_the_one_for_the_url_s_scheme(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", str(PROXY))

    assert env_proxy(TARGET) is None
    assert env_proxy("https://data.example.invalid/data") == PROXY
