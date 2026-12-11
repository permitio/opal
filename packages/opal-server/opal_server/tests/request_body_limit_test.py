"""The server refuses a request body larger than OPAL_MAX_REQUEST_BODY_BYTES
before any route sees the request.

FastAPI reads and parses a route's body before it runs the route's
dependencies, authentication included, so the limit applies ahead of
routing. A request that declares a larger Content-Length gets 413 and
nothing reads its body. A body sent without a Content-Length (chunked)
is counted as the server reads it, and the request gets 413 once it
passes the limit. A malformed Content-Length gets 400. Under the limit
the routes answer as before. 0 sets no limit, and websocket connections
are not limited.

The tests run the real OpalServer app with a small limit.
"""

import json
from typing import List, Optional, Tuple

import pytest
import starlette.requests
from fastapi.testclient import TestClient
from opal_common.authentication import deps as authentication_deps
from opal_common.authentication.signer import JWTSigner
from opal_common.authentication.types import JWTAlgorithm
from opal_common.tests.redaction_fixtures import capture_logs
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.data.data_update_publisher import DataUpdatePublisher
from opal_server.middleware import RequestBodyLimitMiddleware, _BodyTooLarge
from opal_server.server import OpalServer
from opal_server.tests.scoped_topic_subscriptions_test import (
    AUDIENCE,
    ISSUER,
    PRIVATE_KEY,
    _token,
)

LIMIT = 1024
MIB = 1024 * 1024
MASTER_TOKEN = "master-token-for-the-body-limit-tests"

# Every route that takes a body.
ROUTES_WITH_A_BODY = [
    ("POST", "/data/config"),
    ("POST", "/data/callback_report"),
    ("PUT", "/scopes"),
    ("POST", "/scopes/any-scope/data/update"),
    ("POST", "/token"),
    ("POST", "/webhook"),
]


def _update(size: int) -> bytes:
    """A data update of exactly ``size`` bytes."""
    empty = b'{"entries":[],"reason":""}'
    body = b'{"entries":[],"reason":"' + b"x" * (size - len(empty)) + b'"}'
    assert len(body) == size
    return body


def _datasource_headers() -> dict:
    return {
        "Authorization": f"Bearer {_token(peer_type='datasource')}",
        "content-type": "application/json",
    }


def _server(monkeypatch, tmp_path, limit: Optional[int] = LIMIT) -> OpalServer:
    """The real server, with scopes on so that their routes are mounted."""
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path / "base"))
    if limit is not None:
        monkeypatch.setattr(
            opal_server_config, "MAX_REQUEST_BODY_BYTES", limit, raising=False
        )
    signer = JWTSigner(
        private_key=PRIVATE_KEY,
        public_key=PRIVATE_KEY.public_key(),
        algorithm=JWTAlgorithm.RS256,
        audience=AUDIENCE,
        issuer=ISSUER,
    )
    return OpalServer(
        init_policy_watcher=False,
        broadcaster_uri=None,
        enable_jwks_endpoint=False,
        signer=signer,
        master_token=MASTER_TOKEN,
    )


class _Calls:
    """Counts what runs behind the limit: body reads, token checks and
    published updates."""

    def __init__(self, monkeypatch):
        self.body_reads = 0
        self.token_checks = 0
        self.published: List[object] = []
        real_body = starlette.requests.Request.body
        real_verify = authentication_deps.verify_logged_in

        async def counting_body(request):
            self.body_reads += 1
            return await real_body(request)

        def counting_verify(verifier, token):
            self.token_checks += 1
            return real_verify(verifier, token)

        async def recording_publish(publisher, update):
            self.published.append(update)

        monkeypatch.setattr(starlette.requests.Request, "body", counting_body)
        monkeypatch.setattr(authentication_deps, "verify_logged_in", counting_verify)
        monkeypatch.setattr(
            DataUpdatePublisher, "publish_data_updates", recording_publish
        )


@pytest.fixture
def server(monkeypatch, tmp_path) -> OpalServer:
    return _server(monkeypatch, tmp_path)


@pytest.fixture
def client(server) -> TestClient:
    return TestClient(server.app, raise_server_exceptions=False)


@pytest.fixture
def calls(monkeypatch) -> _Calls:
    return _Calls(monkeypatch)


async def _send_in_chunks(
    app, path: str, chunks: List[bytes], headers: Tuple = ()
) -> Tuple[int, bytes, int]:
    """POSTs ``chunks`` to ``app`` as the server hands a chunked body to it:

    one ``http.request`` message per chunk, no Content-Length unless given in
    ``headers``. Returns the status, the response body and how many chunks
    the app read.
    """
    pending = list(chunks)
    chunks_read = 0
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [
            (b"host", b"testserver"),
            (b"content-type", b"application/json"),
            *headers,
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
    }

    async def receive():
        nonlocal chunks_read
        if not pending:
            return {"type": "http.disconnect"}
        chunks_read += 1
        chunk = pending.pop(0)
        return {"type": "http.request", "body": chunk, "more_body": bool(pending)}

    starts = []
    body = b""

    async def send(message):
        nonlocal body
        if message["type"] == "http.response.start":
            starts.append(message["status"])
        elif message["type"] == "http.response.body":
            body += message.get("body", b"")

    await app(scope, receive, send)
    assert len(starts) == 1, f"the response started {len(starts)} times: {starts}"
    return starts[0], body, chunks_read


def test_the_limit_defaults_to_10_mib(monkeypatch):
    monkeypatch.delenv("OPAL_MAX_REQUEST_BODY_BYTES", raising=False)
    assert OpalServerConfig(prefix="OPAL_").MAX_REQUEST_BODY_BYTES == 10 * MIB


def test_the_limit_is_read_from_its_environment_variable(monkeypatch):
    monkeypatch.setenv("OPAL_MAX_REQUEST_BODY_BYTES", "2048")
    assert OpalServerConfig(prefix="OPAL_").MAX_REQUEST_BODY_BYTES == 2048


@pytest.mark.parametrize("method,path", ROUTES_WITH_A_BODY)
def test_a_body_over_the_limit_gets_413_before_the_route_reads_it(
    client, calls, method, path
):
    response = client.request(
        method,
        path,
        content=b"x" * (LIMIT + 1),
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 413
    assert response.json() == {"detail": "Request body too large"}
    assert calls.body_reads == 0
    assert calls.token_checks == 0


def test_a_body_over_the_limit_gets_413_with_a_valid_token(client, calls):
    response = client.post(
        "/data/config", content=_update(LIMIT + 1), headers=_datasource_headers()
    )
    assert response.status_code == 413
    assert calls.body_reads == 0
    assert calls.token_checks == 0
    assert calls.published == []


def test_under_the_limit_an_update_without_a_token_gets_401(client, calls):
    response = client.post(
        "/data/config",
        content=_update(LIMIT - 1),
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 401
    assert calls.token_checks == 1
    assert calls.published == []


@pytest.mark.parametrize("size", [LIMIT - 1, LIMIT], ids=["under", "at the limit"])
def test_an_update_up_to_the_limit_with_a_datasource_token_is_published(
    client, calls, size
):
    response = client.post(
        "/data/config", content=_update(size), headers=_datasource_headers()
    )
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert len(calls.published) == 1


def test_a_chunked_body_over_the_limit_gets_413(client, calls):
    def chunks():
        yield _update(LIMIT + 1)

    request = client.build_request(
        "POST", "/data/config", content=chunks(), headers=_datasource_headers()
    )
    assert "content-length" not in request.headers
    assert request.headers["transfer-encoding"] == "chunked"
    response = client.send(request)
    assert response.status_code == 413
    assert response.json() == {"detail": "Request body too large"}
    assert calls.token_checks == 0
    assert calls.published == []


def test_a_chunked_body_at_the_limit_is_published(client, calls):
    def chunks():
        yield _update(LIMIT)

    response = client.post(
        "/data/config", content=chunks(), headers=_datasource_headers()
    )
    assert response.status_code == 200
    assert len(calls.published) == 1


@pytest.mark.asyncio
async def test_a_chunked_body_is_not_read_past_the_limit(server, calls):
    body = _update(100 * 256)
    chunks = [body[start : start + 256] for start in range(0, len(body), 256)]
    status, response_body, chunks_read = await _send_in_chunks(
        server.app, "/data/config", chunks
    )
    assert status == 413
    assert json.loads(response_body) == {"detail": "Request body too large"}
    # The chunk that passes the limit is the last one the app gets.
    assert chunks_read == LIMIT // 256 + 1
    assert calls.token_checks == 0
    assert calls.published == []


@pytest.mark.asyncio
async def test_chunks_that_add_up_to_the_limit_are_read_whole(server, calls):
    body = _update(LIMIT)
    chunks = [body[start : start + 256] for start in range(0, len(body), 256)]
    status, _, chunks_read = await _send_in_chunks(
        server.app,
        "/data/config",
        chunks,
        headers=(
            (b"authorization", f"Bearer {_token(peer_type='datasource')}".encode()),
        ),
    )
    assert status == 200
    assert chunks_read == len(chunks)
    assert len(calls.published) == 1


@pytest.mark.asyncio
async def test_a_declared_length_over_the_limit_gets_413_before_any_body_is_read(
    server, calls
):
    """The Content-Length alone refuses the request: none of the body is read,
    however little of it follows."""
    status, body, chunks_read = await _send_in_chunks(
        server.app,
        "/data/config",
        [b"{}"],
        headers=((b"content-length", str(LIMIT + 1).encode()),),
    )
    assert status == 413
    assert json.loads(body) == {"detail": "Request body too large"}
    assert chunks_read == 0
    assert calls.body_reads == 0
    assert calls.token_checks == 0


@pytest.mark.asyncio
async def test_a_body_longer_than_its_content_length_is_still_counted(server, calls):
    """The server frames the body by its Content-Length, so this does not
    happen behind uvicorn; the count does not depend on it."""
    body = _update(LIMIT + 1)
    status, _, _ = await _send_in_chunks(
        server.app,
        "/data/config",
        [body[:512], body[512:]],
        headers=((b"content-length", b"10"),),
    )
    assert status == 413
    assert calls.published == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content_length",
    [b"ten", b"-1", b"1.5", b"+10", b"1_0", b"0x10", b"", "²".encode("latin-1")],
    ids=repr,
)
async def test_a_malformed_content_length_gets_400(server, calls, content_length):
    status, body, chunks_read = await _send_in_chunks(
        server.app,
        "/data/config",
        [_update(LIMIT - 1)],
        headers=((b"content-length", content_length),),
    )
    assert status == 400
    assert json.loads(body) == {"detail": "Invalid Content-Length header"}
    assert chunks_read == 0
    assert calls.token_checks == 0


@pytest.mark.asyncio
async def test_a_content_length_too_long_to_convert_gets_400(server, calls):
    status, _, chunks_read = await _send_in_chunks(
        server.app,
        "/data/config",
        [_update(LIMIT - 1)],
        headers=((b"content-length", b"9" * 5000),),
    )
    assert status == 400
    assert chunks_read == 0


def test_a_refused_request_is_logged_once_without_its_body(client, calls):
    canary = b"body-limit-canary"
    with capture_logs() as logs:
        declared = client.post(
            "/data/config",
            content=canary * 100,
            headers={"content-type": "application/json"},
        )

        def chunks():
            yield canary * 100

        streamed = client.put(
            "/scopes", content=chunks(), headers={"content-type": "application/json"}
        )
    assert declared.status_code == 413
    assert streamed.status_code == 413
    warnings = [line for line in logs.text if "WARNING" in line]
    assert len(warnings) == 2, warnings
    assert "/data/config" in warnings[0] and "1700 bytes" in warnings[0]
    assert "/scopes" in warnings[1] and "1700 bytes" in warnings[1]
    assert canary.decode() not in logs.combined


def test_a_refused_request_gets_the_cors_headers_of_any_other_answer(client):
    headers = {"content-type": "application/json", "origin": "https://app.example"}
    refused = client.post("/data/config", content=_update(LIMIT + 1), headers=headers)
    unauthenticated = client.post(
        "/data/config", content=_update(LIMIT), headers=headers
    )
    assert refused.status_code == 413
    assert unauthenticated.status_code == 401
    cors = {
        name: value
        for name, value in unauthenticated.headers.items()
        if name.startswith("access-control-")
    }
    assert cors
    assert {name: refused.headers.get(name) for name in cors} == cors


def test_the_server_applies_the_default_limit(monkeypatch, tmp_path, calls):
    monkeypatch.delenv("OPAL_MAX_REQUEST_BODY_BYTES", raising=False)
    monkeypatch.setattr(
        opal_server_config,
        "MAX_REQUEST_BODY_BYTES",
        OpalServerConfig(prefix="OPAL_").MAX_REQUEST_BODY_BYTES,
        raising=False,
    )
    client = TestClient(_server(monkeypatch, tmp_path, limit=None).app)
    headers = {"content-type": "application/json"}
    over = client.post("/data/config", content=_update(10 * MIB + 1), headers=headers)
    at = client.post("/data/config", content=_update(10 * MIB), headers=headers)
    assert over.status_code == 413
    assert at.status_code == 401


def test_a_limit_of_0_sets_no_limit(monkeypatch, tmp_path, calls):
    client = TestClient(_server(monkeypatch, tmp_path, limit=0).app)
    response = client.post(
        "/data/config", content=_update(10 * MIB + 1), headers=_datasource_headers()
    )
    assert response.status_code == 200
    assert len(calls.published) == 1


def test_a_negative_limit_stops_the_server_from_starting(monkeypatch, tmp_path):
    with pytest.raises(ValueError, match="OPAL_MAX_REQUEST_BODY_BYTES"):
        _server(monkeypatch, tmp_path, limit=-1)


def test_a_websocket_connection_is_not_limited(client):
    """Neither its handshake, though it declares a Content-Length over the
    limit, nor a message larger than the limit."""
    call_id = "x" * (LIMIT * 4)
    headers = {
        "Authorization": f"Bearer {_token(peer_type='client')}",
        "content-length": str(LIMIT + 1),
    }
    with client.websocket_connect("/ws", headers=headers) as websocket:
        websocket.send_text(
            json.dumps(
                {"request": {"method": "_ping_", "arguments": {}, "call_id": call_id}}
            )
        )
        reply = websocket.receive_json()
    assert reply["response"]["call_id"] == call_id


@pytest.mark.asyncio
async def test_an_app_that_reads_on_past_the_limit_gets_no_more_of_the_body():
    reads_refused = 0

    async def app(scope, receive, send):
        nonlocal reads_refused
        for _ in range(3):
            try:
                await receive()
            except Exception:
                reads_refused += 1
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"read on"})

    limited = RequestBodyLimitMiddleware(app, max_body_bytes=LIMIT)
    with capture_logs() as logs:
        status, body, chunks_read = await _send_in_chunks(
            limited, "/read-on", [b"x" * (LIMIT + 1)] * 3
        )
    assert status == 413
    assert json.loads(body) == {"detail": "Request body too large"}
    assert reads_refused == 3
    assert chunks_read == 1
    assert len([line for line in logs.text if "WARNING" in line]) == 1


@pytest.mark.asyncio
async def test_a_request_whose_response_has_started_is_aborted_at_the_limit():
    sent = []

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        while (await receive()).get("more_body"):
            pass

    async def receive():
        return {"type": "http.request", "body": b"x" * 256, "more_body": True}

    async def send(message):
        sent.append(message)

    limited = RequestBodyLimitMiddleware(app, max_body_bytes=LIMIT)
    scope = {"type": "http", "method": "POST", "path": "/stream", "headers": []}
    with pytest.raises(_BodyTooLarge):
        await limited(scope, receive, send)
    assert sent == [{"type": "http.response.start", "status": 200, "headers": []}]


@pytest.mark.asyncio
async def test_a_response_started_before_the_limit_is_not_cut_short():
    """When the app handles the failed read itself, its response goes out as it
    writes it, with no 413 after it."""

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        try:
            while (await receive()).get("more_body"):
                pass
        except Exception:
            pass
        await send({"type": "http.response.body", "body": b"done"})

    limited = RequestBodyLimitMiddleware(app, max_body_bytes=LIMIT)
    status, body, chunks_read = await _send_in_chunks(
        limited, "/stream", [b"x" * 256] * 8
    )
    assert (status, body) == (200, b"done")
    assert chunks_read == LIMIT // 256 + 1
