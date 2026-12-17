"""When the server cannot fetch the external data config, its log says why.

With ``OPAL_DATA_CONFIG_EXTERNAL_SOURCE_FETCH`` unset (it is on by
default), a request the server cannot complete (the host does not answer,
TLS fails, no answer in time, a URL the client cannot use) is a 502 for the
caller, and the server's WARNING gives the reason: the error's type and
message, with the source's URL credentials masked. No log line holds the
caller's token. The caller's 502 says only that the source could not be
reached. An error that is not about the
request (a bug) is not turned into a 502: it propagates.

The server reads the source's answer under
``OPAL_HTTP_FETCHER_MAX_RESPONSE_BYTES``, counted after decompression, as
the client does. An answer over it is a 502: a ``Content-Length`` over it
before the body is read, a body that grows past it at that point. The
read stops there, and one WARNING names the source's scheme, host and port
and the limit, never the body. 0 sets no limit.
"""

import asyncio
import contextlib
import gzip
import json
from typing import TYPE_CHECKING, Any, Never, cast

import pytest
from opal_common.config import opal_common_config
from opal_common.schemas.data import DataSourceConfig
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.tests.loop_clock import LoopClock
from opal_server.config import opal_server_config
from opal_server.data import external_source
from opal_server.tests.data_config_external_fetch_test import (
    CONFIG,
    _fetch_setting,
    _get,
    _opal,
    _token,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable
    from ssl import SSLContext

    import httpx
    from opal_server.tests.conftest import TlsCert

#: What asyncio.start_server calls with each connection.
type _Handler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]

_FAILED = "Fetching the external data config"
_SETTING = "OPAL_HTTP_FETCHER_MAX_RESPONSE_BYTES"
LIMIT = 4096


@pytest.fixture(autouse=True)
def fetch_default(monkeypatch: pytest.MonkeyPatch) -> None:
    _fetch_setting(monkeypatch, None)


async def _fetch_failure(url: str) -> tuple[httpx.Response, dict[str, Any], str]:
    token = _token()
    with capture_records() as logs:
        async with _opal(url) as opal:
            response = await _get(opal, token)
    [line] = starting_with(logs.emitted, _FAILED)
    assert not [record for record in logs.emitted if token in record["message"]]
    return response, line, token


@contextlib.asynccontextmanager
async def _tcp_server(handler: _Handler, ssl: SSLContext | None = None) -> AsyncGenerator[int]:
    server = await asyncio.start_server(handler, "127.0.0.1", 0, ssl=ssl)
    try:
        # An AF_INET socket's name is (host, port).
        yield cast("int", server.sockets[0].getsockname()[1])
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_an_unreachable_host_is_logged_with_the_connect_error() -> None:
    response, line, token = await _fetch_failure("http://127.0.0.1:9/config")
    assert response.status_code == 502
    assert "ClientConnectorError" in line["message"]
    assert "127.0.0.1:9" in line["message"]
    assert line["level"].name == "WARNING"
    assert token not in line["message"]
    assert response.json()["detail"] == (
        "Could not get the data config: the external source could not be reached"
    )


@pytest.mark.asyncio
async def test_a_tls_failure_is_logged_with_its_reason(tls_cert: TlsCert) -> None:
    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read(100)
        writer.close()

    async with _tcp_server(handler, ssl=tls_cert.context) as port:
        response, line, _ = await _fetch_failure(f"https://127.0.0.1:{port}/config")
    assert response.status_code == 502
    assert "certificate verify failed" in line["message"].lower()


@pytest.mark.asyncio
async def test_no_answer_in_time_is_logged_with_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(external_source, "EXTERNAL_SOURCE_TIMEOUT_SECONDS", 3600)
    clock = LoopClock()
    asked = asyncio.Event()

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        asked.set()
        await reader.read()  # no answer: it waits for the server to hang up
        writer.close()

    async with _tcp_server(handler) as port:
        fetch = asyncio.create_task(_fetch_failure(f"http://127.0.0.1:{port}/config"))
        await asyncio.wait_for(asked.wait(), 30)
        clock.advance(3601)  # aiohttp ends a long limit on a whole second
        response, line, _ = await asyncio.wait_for(fetch, 30)
    assert response.status_code == 502
    assert "no answer within 3600 s" in line["message"]


@pytest.mark.asyncio
async def test_a_url_with_credentials_is_logged_with_them_masked() -> None:
    response, line, token = await _fetch_failure(
        "http://user:s3cret-pw@127.0.0.1:9/config?token=s3cret-query"
    )
    assert response.status_code == 502
    assert "ValueError" in line["message"]
    for secret in ("s3cret-pw", "s3cret-query", token):
        assert secret not in line["message"]
        assert secret not in response.text


@pytest.mark.asyncio
async def test_a_bug_is_not_turned_into_a_502(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args: Any, **_kwargs: Any) -> Never:
        msg = "a bug in the fetch"
        raise TypeError(msg)

    monkeypatch.setattr(external_source.aiohttp, "ClientSession", broken)
    with pytest.raises(TypeError, match="a bug in the fetch"):
        async with _opal("http://127.0.0.1:9/config") as opal:
            await _get(opal, _token())


def _config_of(size: int) -> bytes:
    """``CONFIG`` as JSON, padded with spaces to ``size`` bytes."""
    body = json.dumps(CONFIG).encode()
    assert len(body) <= size
    return body + b" " * (size - len(body))


class _Source:
    """An external source that answers 200 with ``body``, and records how much of it it sent.

    It sends ``body`` in chunks of a chunked body or with its
    ``Content-Length``, and records how much of it it could send.
    """

    def __init__(
        self,
        body: bytes,
        *,
        chunked: bool = False,
        chunk_bytes: int = 1000,
        encoding: str | None = None,
    ) -> None:
        self.body = body
        self.chunked = chunked
        self.chunk_bytes = chunk_bytes
        self.encoding = encoding
        self.sent = 0
        self.cut_off = False
        self.done = asyncio.Event()

    def _head(self) -> bytes:
        lines: list[str] = ["HTTP/1.1 200 OK", "Content-Type: application/json"]
        if self.encoding is not None and self.encoding != "":
            lines.append(f"Content-Encoding: {self.encoding}")
        if self.chunked:
            lines.append("Transfer-Encoding: chunked")
        else:
            lines.append(f"Content-Length: {len(self.body)}")
        return ("\r\n".join(lines) + "\r\n\r\n").encode()

    def _framed(self, chunk: bytes) -> bytes:
        if not self.chunked:
            return chunk
        return b"%x\r\n%s\r\n" % (len(chunk), chunk)

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(self._head())
            for start in range(0, len(self.body), self.chunk_bytes):
                chunk = self.body[start : start + self.chunk_bytes]
                writer.write(self._framed(chunk))
                await writer.drain()
                self.sent += len(chunk)
            if self.chunked:
                writer.write(b"0\r\n\r\n")
                await writer.drain()
        except ConnectionError:
            self.cut_off = True
        finally:
            writer.close()
            self.done.set()


@pytest.fixture
def limit(monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_MAX_RESPONSE_BYTES", LIMIT)
    return LIMIT


async def _served_config(port: int) -> DataSourceConfig:
    async with _opal(f"http://127.0.0.1:{port}/config") as opal:
        response = await _get(opal, _token())
    assert response.status_code == 200, response.text
    return DataSourceConfig.model_validate(response.json())


async def _refused_for_its_size(port: int) -> None:
    """GET /data/config from the source on ``port``: a 502 that names the limit, one WARNING.

    A 502 that names the limit, and one WARNING, which names the source's scheme, host and port
    and the limit, and neither the rest of its URL, the body nor the
    caller's token.
    """
    token = _token()
    with capture_records() as logs:
        async with _opal(f"http://127.0.0.1:{port}/config?tenant=a") as opal:
            response = await _get(opal, token)
    assert response.status_code == 502, response.text
    assert response.json()["detail"] == (
        "Could not get the data config: the external source's answer is larger "
        f"than {_SETTING} ({LIMIT} bytes)"
    )
    [line] = [record for record in logs.emitted if record["level"].no >= 30]
    assert line["level"].name == "WARNING"
    message = line["message"]
    assert message.startswith(f"{_FAILED} from http://127.0.0.1:{port} failed")
    assert f"{_SETTING} ({LIMIT} bytes)" in message
    for unlogged in ("/config", "tenant=a", "data.example.com", token):
        assert unlogged not in message


@pytest.mark.asyncio
@pytest.mark.usefixtures("limit")
async def test_an_answer_one_byte_over_the_limit_is_a_502_with_one_warning() -> None:
    source = _Source(_config_of(LIMIT + 1), chunked=True)
    async with _tcp_server(source.handle) as port:
        await _refused_for_its_size(port)


@pytest.mark.asyncio
@pytest.mark.usefixtures("limit")
async def test_the_read_stops_at_the_limit_and_the_connection_is_closed() -> None:
    """The server's read of an answer over the limit stops there, and closes the connection.

    A body far larger than the socket buffers between the two: the source
    can send all of it only if the server reads all of it.
    """
    source = _Source(_config_of(32 * 1024**2), chunked=True, chunk_bytes=64 * 1024)
    async with _tcp_server(source.handle) as port:
        await _refused_for_its_size(port)
        await source.done.wait()
    assert source.cut_off
    assert source.sent < len(source.body)


@pytest.mark.asyncio
@pytest.mark.usefixtures("limit")
async def test_a_content_length_over_the_limit_is_refused_before_the_body() -> None:
    """A Content-Length over the limit is refused before any of the body is read.

    The source declares a body over the limit and sends none of it: only
    the header can have refused it.
    """
    went = asyncio.Event()

    async def declare_and_hold(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            b"Content-Length: %d\r\n\r\n" % (LIMIT + 1)
        )
        await writer.drain()
        await reader.read()
        went.set()
        writer.close()

    async with _tcp_server(declare_and_hold) as port:
        await _refused_for_its_size(port)
        await went.wait()


@pytest.mark.asyncio
@pytest.mark.usefixtures("limit")
async def test_a_gzip_answer_is_counted_after_decompression() -> None:
    body = gzip.compress(_config_of(LIMIT * 50))
    assert len(body) < LIMIT
    source = _Source(body, encoding="gzip")
    async with _tcp_server(source.handle) as port:
        await _refused_for_its_size(port)


@pytest.mark.asyncio
@pytest.mark.usefixtures("limit")
@pytest.mark.parametrize(
    ("chunked", "encoding"),
    [(False, None), (True, None), (False, "gzip")],
    ids=["content-length", "chunked", "gzip"],
)
async def test_an_answer_at_the_limit_is_served(*, chunked: bool, encoding: str | None) -> None:
    body = _config_of(LIMIT)
    if encoding == "gzip":
        body = gzip.compress(body)
    source = _Source(body, chunked=chunked, encoding=encoding)
    async with _tcp_server(source.handle) as port:
        served = await _served_config(port)
    assert served == DataSourceConfig.model_validate(CONFIG)


@pytest.mark.asyncio
@pytest.mark.parametrize("chunked", [False, True], ids=["content-length", "chunked"])
async def test_zero_sets_no_limit(monkeypatch: pytest.MonkeyPatch, *, chunked: bool) -> None:
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_MAX_RESPONSE_BYTES", 0)
    source = _Source(_config_of(LIMIT * 256), chunked=chunked, chunk_bytes=64 * 1024)
    async with _tcp_server(source.handle) as port:
        served = await _served_config(port)
    assert served == DataSourceConfig.model_validate(CONFIG)
    assert source.sent == len(source.body)


@pytest.mark.asyncio
async def test_the_openapi_schema_lists_the_502_and_when_the_307_comes() -> None:
    async with _opal("http://127.0.0.1:9/config") as opal:
        schema = (await opal.get("/openapi.json")).json()
    route = schema["paths"][opal_server_config.DATA_CONFIG_ROUTE]["get"]
    responses = route["responses"]
    assert _SETTING in responses["502"]["description"]
    redirect = responses["307"]["description"]
    assert "OPAL_DATA_CONFIG_EXTERNAL_SOURCE_FETCH=false" in redirect
