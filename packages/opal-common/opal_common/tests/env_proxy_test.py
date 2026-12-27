"""The proxy a request sent without aiohttp's ``trust_env`` goes through, with its credentials.

``env_proxy_options`` gives the proxy, with the credentials, that ``trust_env`` would use: from
HTTP_PROXY, HTTPS_PROXY and NO_PROXY, with credentials from the proxy's URL or else from the netrc
file for the proxy's host. Nothing the netrc file holds for the requested URL's own host is used.

The credentials are not left in the proxy's URL, which aiohttp shows in the message of an error
such as a CONNECT the proxy refuses. They go in a Proxy-Authorization header: with the CONNECT of
an https request, and in the request itself for an http one, which goes to the proxy whole.

``get_through_env_proxy`` takes those options for each URL that a request is redirected to, and
follows the redirects as aiohttp does.
"""

import asyncio
import threading
from collections.abc import AsyncIterator
from pathlib import Path

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import encode_basic_auth, web
from aiohttp.test_utils import TestServer
from opal_common import http_utils
from opal_common.http_utils import ProxyOptions, env_proxy_options, get_through_env_proxy
from opal_common.tests.http_env_fixtures import clear_proxy_env, write_netrc
from yarl import URL

PROXY = URL("http://proxy.example.invalid:3128")
TARGET = "http://data.example.invalid/data"
SECURE_TARGET = "https://data.example.invalid/data"
OWN_HEADERS = {"Authorization": "Bearer data-token"}
CREDENTIALS = pytest.mark.parametrize(
    ("login", "password"),
    [("proxy-user", "proxy-password"), ("a@b c", "p%41:/@ss"), ("proxy-user", "")],
    ids=["plain", "characters-a-url-encodes", "empty-password"],
)


@pytest.fixture(autouse=True)
def netrc(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """An empty netrc file, and no proxy in the environment."""
    clear_proxy_env(monkeypatch)
    return write_netrc(monkeypatch, tmp_path, "")


def _holds(netrc: Path, entry: str) -> None:
    """The netrc file holds ``entry``."""
    netrc.write_text(f"{entry}\n")


def _authorization(login: str, password: str) -> dict[str, str]:
    """The Proxy-Authorization header aiohttp makes of a proxy's credentials."""
    return {"Proxy-Authorization": encode_basic_auth(login, password, encoding="latin1")}


@pytest.mark.asyncio
async def test_a_proxy_without_credentials_is_given_as_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTP_PROXY", str(PROXY))
    expected: ProxyOptions = {"headers": OWN_HEADERS, "proxy": PROXY, "proxy_headers": None}

    assert await env_proxy_options(TARGET, OWN_HEADERS) == expected
    assert await env_proxy_options(URL(TARGET), OWN_HEADERS) == expected


@pytest.mark.asyncio
@CREDENTIALS
async def test_the_proxy_url_s_credentials_go_in_an_http_request_s_headers(
    monkeypatch: pytest.MonkeyPatch, login: str, password: str
) -> None:
    monkeypatch.setenv("HTTP_PROXY", str(PROXY.with_user(login).with_password(password)))

    assert await env_proxy_options(TARGET, OWN_HEADERS) == {
        "headers": OWN_HEADERS | _authorization(login, password),
        "proxy": PROXY,
        "proxy_headers": None,
    }


@pytest.mark.asyncio
@CREDENTIALS
async def test_the_proxy_url_s_credentials_go_only_with_an_https_request_s_connect(
    monkeypatch: pytest.MonkeyPatch, login: str, password: str
) -> None:
    """The request itself goes through the CONNECT's tunnel to the requested host."""
    monkeypatch.setenv("HTTPS_PROXY", str(PROXY.with_user(login).with_password(password)))

    assert await env_proxy_options(SECURE_TARGET, OWN_HEADERS) == {
        "headers": OWN_HEADERS,
        "proxy": PROXY,
        "proxy_headers": _authorization(login, password),
    }


@pytest.mark.asyncio
async def test_the_proxy_takes_its_credentials_from_netrc(
    monkeypatch: pytest.MonkeyPatch, netrc: Path
) -> None:
    _holds(netrc, f"machine {PROXY.host} login netrc-user password netrc-password")
    monkeypatch.setenv("HTTP_PROXY", str(PROXY))

    options = await env_proxy_options(TARGET, {})

    assert (options["proxy"], options["headers"]) == (
        PROXY,
        _authorization("netrc-user", "netrc-password"),
    )


@pytest.mark.asyncio
async def test_the_proxy_url_s_credentials_win_over_netrc(
    monkeypatch: pytest.MonkeyPatch, netrc: Path
) -> None:
    _holds(netrc, f"machine {PROXY.host} login netrc-user password netrc-password")
    monkeypatch.setenv("HTTP_PROXY", str(PROXY.with_user("url-user").with_password("url-pw")))

    options = await env_proxy_options(TARGET, {})

    assert options["headers"] == _authorization("url-user", "url-pw")


@pytest.mark.asyncio
async def test_no_netrc_credentials_of_the_requested_host_are_used(
    monkeypatch: pytest.MonkeyPatch, netrc: Path
) -> None:
    _holds(netrc, "machine data.example.invalid login netrc-user password netrc-password")
    monkeypatch.setenv("HTTP_PROXY", str(PROXY))

    assert await env_proxy_options(TARGET, {}) == {
        "headers": {},
        "proxy": PROXY,
        "proxy_headers": None,
    }


@pytest.mark.asyncio
async def test_the_proxy_s_credentials_replace_a_proxy_authorization_the_request_has(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As aiohttp replaces it: one Proxy-Authorization goes, whatever the case of its name."""
    monkeypatch.setenv("HTTP_PROXY", str(PROXY.with_user("proxy-user").with_password("pw")))

    options = await env_proxy_options(TARGET, {"proxy-authorization": "Basic b3RoZXI6b3RoZXI="})

    assert options["headers"] == _authorization("proxy-user", "pw")


@pytest.mark.asyncio
async def test_a_host_no_proxy_names_goes_direct(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTP_PROXY", str(PROXY.with_user("proxy-user").with_password("pw")))
    monkeypatch.setenv("NO_PROXY", "data.example.invalid")

    assert await env_proxy_options(TARGET, OWN_HEADERS) == {
        "headers": OWN_HEADERS,
        "proxy": None,
        "proxy_headers": None,
    }


@pytest.mark.asyncio
async def test_the_proxy_is_the_one_for_the_url_s_scheme(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", str(PROXY))

    assert (await env_proxy_options(TARGET, {}))["proxy"] is None
    assert (await env_proxy_options(SECURE_TARGET, {}))["proxy"] == PROXY


@pytest.mark.asyncio
async def test_the_proxy_is_looked_up_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """The lookup reads the netrc file, so it runs in a thread, as aiohttp runs it.

    Mutation: looked up on the event loop, it ran in the event loop's thread.
    """
    threads: list[threading.Thread] = []
    look_up = http_utils.get_env_proxy_for_url

    def recording(url: URL) -> tuple[URL, aiohttp.BasicAuth | None]:
        threads.append(threading.current_thread())
        return look_up(url)

    monkeypatch.setattr(http_utils, "get_env_proxy_for_url", recording)
    monkeypatch.setenv("HTTP_PROXY", str(PROXY))

    assert (await env_proxy_options(TARGET, {}))["proxy"] == PROXY
    assert threads
    assert threading.current_thread() not in threads


class _RefusingProxy:
    """A proxy that answers each request with 407, and keeps the request heads it got."""

    def __init__(self) -> None:
        self.heads: list[str] = []

    async def answer(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.heads.append((await reader.readuntil(b"\r\n\r\n")).decode())
        writer.write(b"HTTP/1.1 407 Proxy Authentication Required\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()
        writer.close()
        await writer.wait_closed()


@pytest.mark.asyncio
async def test_the_error_of_a_connect_the_proxy_refuses_holds_no_password(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As a proxy answers a wrong password with 407.

    aiohttp's ClientHttpProxyError names the proxy's URL, and logs and traces record its message.

    Mutation: with the credentials left in the proxy's URL, the message held the password.
    """
    password = "proxy-password-1234"
    proxy = _RefusingProxy()
    server = await asyncio.start_server(proxy.answer, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setenv("HTTPS_PROXY", f"http://proxy-user:{password}@127.0.0.1:{port}")
    try:
        options = await env_proxy_options(SECURE_TARGET, {})
        async with aiohttp.ClientSession() as session:
            with pytest.raises(aiohttp.ClientHttpProxyError) as refused:
                async with session.get(SECURE_TARGET, **options):
                    pass
    finally:
        server.close()
        await server.wait_closed()

    error = refused.value
    assert error.status == 407
    assert password not in str(error)
    assert password not in str(error.request_info.real_url)
    [head] = proxy.heads
    request_line, *header_lines = head.removesuffix("\r\n\r\n").split("\r\n")
    sent = {name.lower(): value for name, value in (line.split(": ", 1) for line in header_lines)}
    assert request_line == "CONNECT data.example.invalid:443 HTTP/1.1"
    assert (
        sent["proxy-authorization"] == _authorization("proxy-user", password)["Proxy-Authorization"]
    )


class _RedirectingServer:
    """Redirects a path that ``locations`` names to its location, and answers any other with 200.

    It keeps the path and query string of each request, and its Authorization header.
    """

    def __init__(self) -> None:
        self.locations: dict[str, str] = {}
        self.requests: list[tuple[str, str | None]] = []
        app = web.Application()
        app.router.add_get("/{tail:.*}", self._answer)
        self.server = TestServer(app)

    async def _answer(self, request: web.Request) -> web.Response:
        self.requests.append((request.path_qs, request.headers.get("Authorization")))
        if request.path not in self.locations:
            return web.Response()
        return web.Response(status=307, headers={"Location": self.locations[request.path]})


@pytest_asyncio.fixture
async def redirecting() -> AsyncIterator[_RedirectingServer]:
    stand_in = _RedirectingServer()
    async with stand_in.server:
        yield stand_in


@pytest.mark.asyncio
async def test_a_redirect_goes_without_the_query_parameters_of_the_request(
    redirecting: _RedirectingServer,
) -> None:
    """Mutation: with ``params`` kept, they were added to the redirect's URL too."""
    redirecting.locations["/start"] = "/end?step=2"

    async with aiohttp.ClientSession() as session:
        response = await get_through_env_proxy(
            session,
            redirecting.server.make_url("/start"),
            OWN_HEADERS,
            params={"path": ["a", "b"]},
        )

    assert response.status == 200
    assert redirecting.requests == [
        ("/start?path=a&path=b", "Bearer data-token"),
        ("/end?step=2", "Bearer data-token"),
    ]


@pytest.mark.asyncio
async def test_the_credentials_in_a_redirect_s_url_go_on_within_its_origin(
    redirecting: _RedirectingServer,
) -> None:
    """As for an ``external_source_url`` with a user and a password that redirects on its own host.

    Mutation: without them, the last request had no Authorization header.
    """
    next_url = redirecting.server.make_url("/next").with_user("user").with_password("pw")
    redirecting.locations["/start"] = str(next_url)
    redirecting.locations["/next"] = str(redirecting.server.make_url("/end"))

    async with aiohttp.ClientSession() as session:
        response = await get_through_env_proxy(session, redirecting.server.make_url("/start"), {})

    assert response.status == 200
    credentials = encode_basic_auth("user", "pw")
    assert redirecting.requests == [("/start", None), ("/next", credentials), ("/end", credentials)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "location",
    ["http://[::1/end", "http://data.example.invalid:99999/end", "mailto:data@example.invalid"],
    ids=["no-url", "port-out-of-range", "no-host"],
)
async def test_a_redirect_to_no_http_url_fails_as_an_invalid_url(
    redirecting: _RedirectingServer, location: str
) -> None:
    """The error is aiohttp's own, for which the client does not make the request again.

    Mutation: without the conversion, it was a bare ValueError.
    """
    redirecting.locations["/start"] = location

    async with aiohttp.ClientSession() as session:
        with pytest.raises(aiohttp.InvalidURL):
            await get_through_env_proxy(session, redirecting.server.make_url("/start"), {})

    assert redirecting.requests == [("/start", None)]


@pytest.mark.asyncio
async def test_a_redirect_with_an_empty_location_is_the_response(
    redirecting: _RedirectingServer,
) -> None:
    """Mutation: followed to the URL it came from, the request was made until the limit."""
    redirecting.locations["/start"] = ""

    async with aiohttp.ClientSession() as session:
        response = await get_through_env_proxy(session, redirecting.server.make_url("/start"), {})

    assert response.status == 307
    assert redirecting.requests == [("/start", None)]
