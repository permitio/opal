"""A request that carries the client's own Authorization header takes no credentials from ~/.netrc.

aiohttp's ``trust_env`` reads the netrc file (``NETRC``, else ``~/.netrc``) for the host of each
request, and refuses a request with an Authorization header when the file has credentials for that
host, or a ``default`` entry. So OPA with token or OAuth auth, cedar-agent with token auth, and
the policy bundle, the load limit pass and the data sources config of the server, with the
client's token, are requested without ``trust_env``. They go through the proxy that
the environment names (HTTP_PROXY, HTTPS_PROXY, NO_PROXY), with its credentials from its URL or
from the netrc file, as ``trust_env`` would, read in a thread. The proxy's credentials go to the
proxy only, in a Proxy-Authorization header (with the CONNECT of an https request), and into no
error message or log line. A redirect of a request to the server, such as the one to an
``external_source_url``, goes through the proxy that the environment gives its own URL. Without a
token, OPA, cedar-agent and the data sources config still get the netrc file's credentials for
their host, and aiohttp looks the proxy up for each URL.
"""

import asyncio
import contextlib
import datetime as dt
import json
import ssl
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import encode_basic_auth, web
from aiohttp.test_utils import TestServer
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from fastapi import HTTPException
from opal_client.config import opal_client_config
from opal_client.data.updater import DataUpdater
from opal_client.limiter import StartupLoadLimiter
from opal_client.policy.fetcher import PolicyFetcher
from opal_client.policy_store.cedar_client import CedarClient
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_client.policy_store.opa_client import OAuthTokenError, OpaClient
from opal_client.policy_store.schemas import PolicyStoreAuth
from opal_common import http_utils
from opal_common.http_utils import UnexpectedStatusError
from opal_common.tests.http_env_fixtures import (
    PROXY_AUTHORIZATION,
    ProxiedRequest,
    clear_proxy_env,
    redirecting_proxy,
    write_netrc,
)
from opal_common.tests.redaction_fixtures import capture_logs
from tenacity import stop_after_attempt
from yarl import URL

NETRC_USER = "netrc-user"
NETRC_PASSWORD = "netrc-password"
PROXY_USER = "proxy-user"
PROXY_PASSWORD = "proxy:p@ss"
PEER_HOST = "peer.example.invalid"
WRONG_PASSWORD = "wrong-password-1234"
BUNDLE = {"manifest": [], "hash": "abc", "data_modules": [], "policy_modules": []}


class _Peers:
    """OPA, cedar-agent, the OAuth server and the OPAL server in one, or a proxy that answers so.

    Records the host and the credentials of each request by its path. A path that ``redirects``
    names is answered with a redirect to the URL given for it.
    """

    def __init__(self) -> None:
        self.requests: dict[str, dict[str, str | None]] = {}
        self.redirects: dict[str, str] = {}
        app = web.Application()
        app.router.add_get("/opa/v1/policies", self._answer)
        app.router.add_get("/cedar/v1/policies", self._answer)
        app.router.add_get("/server/policy", self._answer)
        app.router.add_get("/server/loadlimit", self._answer)
        app.router.add_get("/server/data/config", self._answer)
        app.router.add_get("/source/config", self._answer)
        app.router.add_post("/token", self._answer)
        self.server = TestServer(app)

    async def _answer(self, request: web.Request) -> web.Response:
        self.requests[request.path] = {
            "host": request.headers.get("Host"),
            "authorization": request.headers.get("Authorization"),
            "proxy-authorization": request.headers.get("Proxy-Authorization"),
        }
        if request.path in self.redirects:
            return web.Response(status=307, headers={"Location": self.redirects[request.path]})
        answers: dict[str, object] = {
            "/opa/v1/policies": {"result": []},
            "/cedar/v1/policies": [],
            "/server/policy": BUNDLE,
            "/server/loadlimit": {},
            "/server/data/config": {"entries": []},
            "/source/config": {"entries": []},
            "/token": {"access_token": "oauth-token", "expires_in": 60},
        }
        return web.json_response(answers[request.path])


@pytest_asyncio.fixture
async def peers(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Peers]:
    clear_proxy_env(monkeypatch)
    stand_in = _Peers()
    async with stand_in.server:
        yield stand_in


def _opa_with_a_token(url: str) -> Awaitable[object]:
    store = OpaClient(f"{url}/opa", opa_auth_token="opa-token", auth_type=PolicyStoreAuth.TOKEN)
    return store.get_policies()


def _opa_with_oauth(url: str) -> Awaitable[object]:
    store = OpaClient(
        f"{url}/opa",
        auth_type=PolicyStoreAuth.OAUTH,
        oauth_client_id="client",
        oauth_client_secret="secret",
        oauth_server=f"{url}/token",
    )
    return store.get_policies()


def _cedar_with_a_token(url: str) -> Awaitable[object]:
    store = CedarClient(
        f"{url}/cedar", cedar_auth_token="agent-token", auth_type=PolicyStoreAuth.TOKEN
    )
    return store.get_policies()


def _policy_bundle(url: str) -> Awaitable[object]:
    policy_fetcher = PolicyFetcher(backend_url=f"{url}/server", token="client-token")
    return policy_fetcher.fetch_policy_bundle_once(["."])


def _load_limit_pass(url: str) -> Awaitable[object]:
    limiter = StartupLoadLimiter(backend_url=f"{url}/server", token="client-token")
    ask_once = limiter.wait_for_server_ready.retry_with(stop=stop_after_attempt(1))
    return ask_once(limiter)


def _data_updater(url: str, token: str | None) -> DataUpdater:
    return DataUpdater(
        token=token,
        pubsub_url="ws://127.0.0.1:1/ws",
        data_sources_config_url=f"{url}/server/data/config",
        policy_store=MockPolicyStoreClient(),
        should_send_reports=False,
    )


def _data_sources_config(url: str) -> Awaitable[object]:
    return _data_updater(url, "client-token").get_policy_data_config()


#: Each request with the client's own Authorization header: the call, its path and the header.
CALLS: dict[str, tuple[Callable[[str], Awaitable[object]], str, str]] = {
    "OPA with a token": (_opa_with_a_token, "/opa/v1/policies", "Bearer opa-token"),
    "OPA with OAuth": (_opa_with_oauth, "/opa/v1/policies", "Bearer oauth-token"),
    "cedar-agent with a token": (_cedar_with_a_token, "/cedar/v1/policies", "agent-token"),
    "the policy bundle": (_policy_bundle, "/server/policy", "Bearer client-token"),
    "the load limit pass": (_load_limit_pass, "/server/loadlimit", "Bearer client-token"),
    "the data sources config": (
        _data_sources_config,
        "/server/data/config",
        "Bearer client-token",
    ),
}


@pytest.mark.parametrize(
    "netrc_line",
    [
        pytest.param(f"machine 127.0.0.1 login {NETRC_USER} password {NETRC_PASSWORD}", id="host"),
        pytest.param(f"default login {NETRC_USER} password {NETRC_PASSWORD}", id="default"),
    ],
)
@pytest.mark.parametrize("call", CALLS)
@pytest.mark.asyncio
async def test_the_request_carries_its_own_authorization_whatever_the_netrc_file_holds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, peers: _Peers, call: str, netrc_line: str
) -> None:
    """Mutation: with ``trust_env``, aiohttp refuses the request with a ValueError."""
    write_netrc(monkeypatch, tmp_path, netrc_line)
    make_call, path, authorization = CALLS[call]

    await make_call(str(peers.server.make_url("")).rstrip("/"))

    assert peers.requests[path]["authorization"] == authorization


@pytest.mark.parametrize("proxy_credentials", ["url", "netrc"])
@pytest.mark.parametrize("call", CALLS)
@pytest.mark.asyncio
async def test_the_request_goes_through_the_environment_s_proxy_with_its_credentials(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    peers: _Peers,
    *,
    call: str,
    proxy_credentials: str,
) -> None:
    """The proxy, here the peers themselves, gets its own credentials and passes the rest.

    Mutation: without the environment's proxy, the peer's host does not resolve.
    """
    proxy = peers.server.make_url("")
    if proxy_credentials == "url":
        proxy = proxy.with_user(PROXY_USER).with_password(PROXY_PASSWORD)
    else:
        write_netrc(
            monkeypatch,
            tmp_path,
            f"machine 127.0.0.1 login {PROXY_USER} password {PROXY_PASSWORD}",
        )
    monkeypatch.setenv("HTTP_PROXY", str(proxy))
    make_call, path, authorization = CALLS[call]

    await make_call("http://peer.example.invalid")

    assert peers.requests[path] == {
        "host": "peer.example.invalid",
        "authorization": authorization,
        "proxy-authorization": encode_basic_auth(PROXY_USER, PROXY_PASSWORD),
    }


def _opa_without_auth(url: str) -> Awaitable[object]:
    return OpaClient(f"{url}/opa").get_policies()


def _cedar_without_auth(url: str) -> Awaitable[object]:
    return CedarClient(f"{url}/cedar").get_policies()


@pytest.mark.parametrize(
    ("make_call", "path"),
    [
        pytest.param(_opa_without_auth, "/opa/v1/policies", id="OPA"),
        pytest.param(_cedar_without_auth, "/cedar/v1/policies", id="cedar-agent"),
    ],
)
@pytest.mark.asyncio
async def test_without_a_token_the_store_gets_the_netrc_file_s_credentials_for_its_host(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    peers: _Peers,
    make_call: Callable[[str], Awaitable[object]],
    path: str,
) -> None:
    """As with ``trust_env`` before, for a store behind a proxy that asks for them."""
    write_netrc(
        monkeypatch, tmp_path, f"machine 127.0.0.1 login {NETRC_USER} password {NETRC_PASSWORD}"
    )

    await make_call(str(peers.server.make_url("")).rstrip("/"))

    assert peers.requests[path]["authorization"] == encode_basic_auth(NETRC_USER, NETRC_PASSWORD)


@pytest.mark.asyncio
async def test_without_a_token_the_data_sources_config_gets_the_netrc_file_s_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, peers: _Peers
) -> None:
    """As with ``trust_env`` before; code that embeds the client may set CLIENT_TOKEN to None."""
    monkeypatch.setattr(opal_client_config, "CLIENT_TOKEN", None)
    write_netrc(
        monkeypatch, tmp_path, f"machine 127.0.0.1 login {NETRC_USER} password {NETRC_PASSWORD}"
    )

    await _data_updater(str(peers.server.make_url("")).rstrip("/"), None).get_policy_data_config()

    assert peers.requests["/server/data/config"]["authorization"] == encode_basic_auth(
        NETRC_USER, NETRC_PASSWORD
    )


@pytest.mark.asyncio
async def test_without_a_token_the_data_sources_config_follows_a_redirect_through_the_proxy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """As with ``trust_env`` before: each URL takes the proxy, and its credentials, it is given.

    Mutation: with the proxy options of the configured URL kept for the redirect, aiohttp dropped
    the proxy's credentials of the http request at the other origin, and the proxy answered 407.
    """
    monkeypatch.setattr(opal_client_config, "CLIENT_TOKEN", None)
    clear_proxy_env(monkeypatch)
    write_netrc(monkeypatch, tmp_path, "")
    redirects = {PEER_HOST: "http://other.example.invalid/data/config"}
    with redirecting_proxy(redirects, b'{"entries": []}', "application/json") as proxy:
        monkeypatch.setenv("HTTP_PROXY", str(proxy.url))
        config = await _data_updater(f"http://{PEER_HOST}", None).get_policy_data_config()

    assert config.entries == []
    assert proxy.requests == [
        ProxiedRequest("GET", PEER_HOST, None, PROXY_AUTHORIZATION),
        ProxiedRequest("GET", "other.example.invalid", None, PROXY_AUTHORIZATION),
    ]


@pytest.mark.parametrize(
    ("call", "answer"),
    [
        ("the policy bundle", BUNDLE),
        ("the load limit pass", {}),
        ("the data sources config", {"entries": []}),
    ],
)
@pytest.mark.asyncio
async def test_a_redirect_of_a_request_to_the_server_carries_the_proxy_s_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, call: str, answer: object
) -> None:
    """The client's token goes to the server's origin only.

    Mutation: with the proxy options of the server's URL kept for the redirect, aiohttp dropped
    the proxy's credentials of the http request at the other origin, and the proxy answered 407.
    """
    clear_proxy_env(monkeypatch)
    write_netrc(monkeypatch, tmp_path, "")
    make_call, _path, authorization = CALLS[call]
    redirects = {PEER_HOST: "http://other.example.invalid/moved"}
    with redirecting_proxy(redirects, json.dumps(answer).encode(), "application/json") as proxy:
        monkeypatch.setenv("HTTP_PROXY", str(proxy.url))
        await make_call(f"http://{PEER_HOST}")

    assert proxy.requests == [
        ProxiedRequest("GET", PEER_HOST, authorization, PROXY_AUTHORIZATION),
        ProxiedRequest("GET", "other.example.invalid", None, PROXY_AUTHORIZATION),
    ]


@pytest.mark.asyncio
async def test_a_redirect_from_a_server_no_proxy_names_goes_through_the_proxy(
    monkeypatch: pytest.MonkeyPatch, peers: _Peers
) -> None:
    """A server on the client's own network, and an ``external_source_url`` outside it.

    Mutation: with the proxy options of the server's URL, none, kept for the redirect, the second
    request went directly to a host that does not resolve.
    """
    peers.redirects["/server/data/config"] = "http://other.example.invalid/config"
    with redirecting_proxy({}, b'{"entries": []}', "application/json") as proxy:
        monkeypatch.setenv("HTTP_PROXY", str(proxy.url))
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        await _data_sources_config(str(peers.server.make_url("")).rstrip("/"))

    assert peers.requests["/server/data/config"]["authorization"] == "Bearer client-token"
    assert proxy.requests == [
        ProxiedRequest("GET", "other.example.invalid", None, PROXY_AUTHORIZATION)
    ]


@pytest.mark.asyncio
async def test_a_redirect_of_the_server_to_a_host_no_proxy_names_goes_to_it_directly(
    monkeypatch: pytest.MonkeyPatch, peers: _Peers
) -> None:
    """A server outside the client's network, and an ``external_source_url`` on it.

    Mutation: with the proxy of the server's URL kept for the redirect, the proxy got the second
    request too.
    """
    source = str(peers.server.make_url("/source/config"))
    with redirecting_proxy({PEER_HOST: source}, b"not the config") as proxy:
        monkeypatch.setenv("HTTP_PROXY", str(proxy.url))
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        await _data_sources_config(f"http://{PEER_HOST}")

    assert [request.host for request in proxy.requests] == [PEER_HOST]
    assert peers.requests == {
        "/source/config": {
            "host": f"127.0.0.1:{peers.server.port}",
            "authorization": None,
            "proxy-authorization": None,
        }
    }


@pytest.mark.parametrize("call", CALLS)
@pytest.mark.asyncio
async def test_the_proxy_and_the_netrc_file_are_read_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch, peers: _Peers, call: str
) -> None:
    """Reading the netrc file would hold the event loop, as aiohttp's ``trust_env`` does not."""
    threads: list[int] = []
    look_up = http_utils.get_env_proxy_for_url

    def recording(url: URL) -> tuple[URL, aiohttp.BasicAuth | None]:
        threads.append(threading.get_ident())
        return look_up(url)

    monkeypatch.setattr(http_utils, "get_env_proxy_for_url", recording)
    make_call, _path, _authorization = CALLS[call]

    await make_call(str(peers.server.make_url("")).rstrip("/"))

    assert threads
    assert threading.get_ident() not in threads


def _certificate_for(host: str, where: Path) -> tuple[Path, Path]:
    """A self-signed certificate for ``host``, and its key: the files' paths."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)])
    now = dt.datetime.now(dt.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = where / "peer.pem", where / "peer.key"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Passes what ``reader`` gets to ``writer`` until either end closes."""
    with contextlib.suppress(ConnectionError, ssl.SSLError):
        while data := await reader.read(2**16):
            writer.write(data)
            await writer.drain()
    writer.close()


class _Proxy:
    """A proxy in front of the peers that asks for credentials.

    It tunnels a CONNECT that carries them to the peers, and takes the TLS of the tunnel itself,
    with a certificate for the requested host. Any other request, an http request that comes to
    it whole or a CONNECT without the credentials, it answers with 407. It keeps the head of each
    request it got.
    """

    def __init__(self, upstream: URL, tls: ssl.SSLContext, authorization: str) -> None:
        self.heads: list[dict[str, str]] = []
        #: where it listens; the fixture sets the port
        self.url = URL("http://127.0.0.1")
        self._upstream = upstream
        self._tls = tls
        self._authorization = authorization

    async def answer(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request_line, *lines = (await reader.readuntil(b"\r\n\r\n")).decode().split("\r\n")
        head = {
            name.lower(): value for name, value in (line.split(": ", 1) for line in lines if line)
        }
        self.heads.append({"request": request_line} | head)
        tunnel = request_line.startswith("CONNECT ")
        if not tunnel or head.get("proxy-authorization") != self._authorization:
            writer.write(
                b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                b'Proxy-Authenticate: Basic realm="proxy"\r\n'
                b"Content-Length: 0\r\nConnection: close\r\n\r\n"
            )
            await writer.drain()
            writer.close()
            return
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await writer.drain()
        await writer.start_tls(self._tls)
        peer_reader, peer_writer = await asyncio.open_connection(
            self._upstream.host, self._upstream.port
        )
        await asyncio.gather(_pipe(reader, peer_writer), _pipe(peer_reader, writer))


@pytest_asyncio.fixture
async def proxy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, peers: _Peers
) -> AsyncIterator[_Proxy]:
    """The proxy, which takes PROXY_USER's PROXY_PASSWORD, at a port of 127.0.0.1.

    The clients trust the certificate it presents for PEER_HOST: it takes the place of aiohttp's
    default trust store, the only one that cedar-agent's and the OAuth server's requests use.
    """
    cert, key = _certificate_for(PEER_HOST, tmp_path)
    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    tls.load_cert_chain(cert, key)
    monkeypatch.setattr(
        aiohttp.connector, "_SSL_CONTEXT_VERIFIED", ssl.create_default_context(cafile=cert)
    )
    stand_in = _Proxy(peers.server.make_url(""), tls, encode_basic_auth(PROXY_USER, PROXY_PASSWORD))
    server = await asyncio.start_server(stand_in.answer, "127.0.0.1", 0)
    stand_in.url = stand_in.url.with_port(server.sockets[0].getsockname()[1])
    try:
        yield stand_in
    finally:
        server.close()
        server.close_clients()
        await server.wait_closed()


@pytest.mark.parametrize("proxy_credentials", ["url", "netrc"])
@pytest.mark.parametrize("call", CALLS)
@pytest.mark.asyncio
async def test_an_https_request_s_connect_carries_the_proxy_s_credentials_and_nothing_else_does(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    peers: _Peers,
    proxy: _Proxy,
    *,
    call: str,
    proxy_credentials: str,
) -> None:
    """The request in the tunnel reaches the peer with its own Authorization only.

    Mutation: with the credentials in the request's headers, the proxy answered the CONNECT
    without them with 407, and the peer would have got them through the tunnel.
    """
    if proxy_credentials == "url":
        proxy_url = proxy.url.with_user(PROXY_USER).with_password(PROXY_PASSWORD)
    else:
        proxy_url = proxy.url
        write_netrc(
            monkeypatch,
            tmp_path,
            f"machine 127.0.0.1 login {PROXY_USER} password {PROXY_PASSWORD}",
        )
    monkeypatch.setenv("HTTPS_PROXY", str(proxy_url))
    make_call, path, authorization = CALLS[call]

    await make_call(f"https://{PEER_HOST}")

    assert peers.requests[path] == {
        "host": PEER_HOST,
        "authorization": authorization,
        "proxy-authorization": None,
    }
    assert {(head["request"], head.get("proxy-authorization")) for head in proxy.heads} == {
        (f"CONNECT {PEER_HOST}:443 HTTP/1.1", encode_basic_auth(PROXY_USER, PROXY_PASSWORD))
    }


@pytest.mark.asyncio
async def test_a_redirect_from_http_to_https_goes_through_the_https_proxy(
    monkeypatch: pytest.MonkeyPatch, peers: _Peers, proxy: _Proxy
) -> None:
    """With HTTPS_PROXY only, an http server is reached directly, and an https source through it.

    Mutation: with the proxy options of the server's URL, none, kept for the redirect, the second
    request went directly to a host that does not resolve.
    """
    peers.redirects["/server/data/config"] = f"https://{PEER_HOST}/source/config"
    proxy_url = proxy.url.with_user(PROXY_USER).with_password(PROXY_PASSWORD)
    monkeypatch.setenv("HTTPS_PROXY", str(proxy_url))

    await _data_sources_config(str(peers.server.make_url("")).rstrip("/"))

    assert peers.requests["/server/data/config"]["authorization"] == "Bearer client-token"
    assert peers.requests["/source/config"] == {
        "host": PEER_HOST,
        "authorization": None,
        "proxy-authorization": None,
    }
    assert [(head["request"], head.get("proxy-authorization")) for head in proxy.heads] == [
        (f"CONNECT {PEER_HOST}:443 HTTP/1.1", encode_basic_auth(PROXY_USER, PROXY_PASSWORD))
    ]


def _messages(error: BaseException) -> str:
    """The messages of ``error`` and of each error it came from.

    Not their reprs: aiohttp's has the request's headers, which is why OPAL logs an error with
    ``describe_error``.
    """
    messages: list[str] = []
    cause: BaseException | None = error
    while cause is not None:
        messages.append(str(cause))
        cause = cause.__cause__ or cause.__context__
    return "\n".join(messages)


def _status(error: BaseException) -> int | None:
    """The status of the answer ``error``, or an error it came from, was raised for."""
    cause: BaseException | None = error
    while cause is not None:
        if isinstance(cause, (UnexpectedStatusError, aiohttp.ClientResponseError)):
            return cause.status
        if isinstance(cause, HTTPException):
            return cause.status_code
        cause = cause.__cause__
    return None


@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize("call", CALLS)
@pytest.mark.asyncio
async def test_a_proxy_that_refuses_the_credentials_finds_them_in_no_error_and_no_log(
    monkeypatch: pytest.MonkeyPatch, proxy: _Proxy, *, call: str, scheme: str
) -> None:
    """As a proxy answers a wrong password: 407, to the CONNECT or to the http request.

    aiohttp names the proxy's URL in the error of a CONNECT the proxy refuses, and the client
    logs the error. The request is made once: the proxy would refuse it again.

    Mutation: with the credentials left in the proxy's URL, the https error and its log line
    held the password.
    """
    proxy_url = proxy.url.with_user(PROXY_USER).with_password(WRONG_PASSWORD)
    monkeypatch.setenv(f"{scheme.upper()}_PROXY", str(proxy_url))
    make_call, _path, _authorization = CALLS[call]

    with (
        capture_logs() as logs,
        pytest.raises(
            (UnexpectedStatusError, OAuthTokenError, HTTPException, aiohttp.ClientResponseError)
        ) as refused,
    ):
        await make_call(f"{scheme}://{PEER_HOST}")

    sent = encode_basic_auth(PROXY_USER, WRONG_PASSWORD)
    assert [head.get("proxy-authorization") for head in proxy.heads] == [sent]
    assert _status(refused.value) == 407
    shown = f"{_messages(refused.value)}\n{logs.combined}"
    assert WRONG_PASSWORD not in shown
    assert sent.removeprefix("Basic ") not in shown
