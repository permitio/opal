"""The netrc file and the proxy that a test's HTTP requests take, in place of the machine's.

aiohttp reads the netrc file that ``NETRC`` names, else ``~/.netrc``, and the proxy that
HTTP_PROXY, HTTPS_PROXY, ALL_PROXY and NO_PROXY give, in upper or lower case.
"""

import threading
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, override

import pytest
from aiohttp import encode_basic_auth
from yarl import URL

NETRC_USER = "netrc-user"
NETRC_PASSWORD = "FAKE-NETRC-PASSWORD-000"
#: The entries of a netrc file that give credentials for a server at 127.0.0.1.
NETRC_ENTRIES = {
    "host": f"machine 127.0.0.1 login {NETRC_USER} password {NETRC_PASSWORD}",
    "default": f"default login {NETRC_USER} password {NETRC_PASSWORD}",
}
PROXY_USER = "proxy-user"
PROXY_PASSWORD = "FAKE-PROXY-PASSWORD-000"
#: The Proxy-Authorization header that carries PROXY_USER's PROXY_PASSWORD.
PROXY_AUTHORIZATION = encode_basic_auth(PROXY_USER, PROXY_PASSWORD)
_PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")


def write_netrc(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, line: str) -> Path:
    """Points NETRC to a file in ``tmp_path`` that holds ``line``, and returns its path."""
    netrc = tmp_path / "netrc"
    netrc.write_text(f"{line}\n")
    netrc.chmod(0o600)
    monkeypatch.setenv("NETRC", str(netrc))
    return netrc


def clear_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unsets HTTP_PROXY, HTTPS_PROXY, ALL_PROXY and NO_PROXY, in upper and lower case."""
    for name in _PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


@dataclass(frozen=True)
class ProxiedRequest:
    """A request a RedirectingProxy got: its method, its Host and its two credentials."""

    method: str
    host: str | None
    authorization: str | None
    proxy_authorization: str | None


@dataclass
class RedirectingProxy:
    """A forward proxy that takes PROXY_USER's PROXY_PASSWORD, and answers for the hosts behind it.

    A request without those credentials it answers with 407. A request for a host that
    ``redirects`` names it answers with a 307 to the URL given for that host, and any other with
    ``body``. It keeps each request it gets.
    """

    redirects: dict[str, str]
    body: bytes
    content_type: str
    requests: list[ProxiedRequest] = field(default_factory=list)
    #: Its URL, with PROXY_USER's PROXY_PASSWORD: what HTTP_PROXY is set to.
    url: URL = field(default_factory=URL)

    def answer(self, request: BaseHTTPRequestHandler) -> None:
        """Answers ``request``, and keeps it."""
        request.rfile.read(int(request.headers.get("Content-Length", 0)))
        host = request.headers.get("Host")
        proxy_authorization = request.headers.get("Proxy-Authorization")
        self.requests.append(
            ProxiedRequest(
                request.command, host, request.headers.get("Authorization"), proxy_authorization
            )
        )
        headers: dict[str, str] = {}
        if proxy_authorization != PROXY_AUTHORIZATION:
            status, body = 407, b""
        elif host in self.redirects:
            status, body = 307, b""
            headers["Location"] = self.redirects[host]
        else:
            status, body = 200, self.body
            headers["Content-Type"] = self.content_type
        request.send_response(status)
        for name, value in headers.items():
            request.send_header(name, value)
        request.send_header("Content-Length", str(len(body)))
        request.end_headers()
        request.wfile.write(body)


@contextmanager
def redirecting_proxy(
    redirects: dict[str, str], body: bytes, content_type: str = "application/octet-stream"
) -> Generator[RedirectingProxy]:
    """A RedirectingProxy, served at a free port of 127.0.0.1 in a thread of its own."""
    proxy = RedirectingProxy(redirects, body, content_type)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            proxy.answer(self)

        def do_POST(self) -> None:
            proxy.answer(self)

        @override
        def log_message(self, format: str, *args: Any) -> None:
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    proxy.url = URL.build(
        scheme="http",
        user=PROXY_USER,
        password=PROXY_PASSWORD,
        host="127.0.0.1",
        port=httpd.server_address[1],
    )
    try:
        yield proxy
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join()
