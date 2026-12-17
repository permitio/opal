"""``OPAL_CLIENT_LOAD_LIMIT_NOTATION`` limits ``GET /loadlimit``, not ``/ws``.

opal-client with ``OPAL_WAIT_ON_SERVER_LOAD`` asks ``GET /loadlimit`` until it
answers 200 before it connects; the setting rate-limits that route, across
all callers of a server worker, so only clients that wait on it are spread
out. ``/ws`` itself is not limited.

With authentication on, the route needs a valid token, and a request without
one answers 401 before the limiter counts it: only token holders can use up
the limit. ``OPAL_CLIENT_LOAD_LIMIT_PER_TOKEN_NOTATION`` adds a limit per
token, checked first, so one token holder cannot use up the shared limit; a
request it refuses is not counted by the shared limit. Without it, a worker
with a shared limit and authentication on logs one WARNING that names it. A
notation the limiter cannot read stops the start. Each case runs on the server's
own app.
"""

import json
import logging
from typing import TYPE_CHECKING

import httpx
import pytest
import websockets
from fastapi.testclient import TestClient
from opal_common.tests.redaction_fixtures import CapturedLogs, capture_logs
from opal_common.utils import get_authorization_header
from opal_server.server import OpalServer
from opal_server.tests.scoped_topic_subscriptions_test import _serving, _token
from opal_server.tests.token_route_master_token_test import _signer

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = [
    pytest.mark.filterwarnings("ignore:The `copy` method is deprecated:DeprecationWarning"),
    # server.py registers its startup and shutdown callbacks with on_event,
    # which FastAPI deprecates; building a server here is not what is tested.
    pytest.mark.filterwarnings(r"ignore:\s*on_event is deprecated:DeprecationWarning"),
    # slowapi tells async endpoints apart with asyncio.iscoroutinefunction, which
    # Python 3.14 deprecates; what the limits do is what is tested here.
    pytest.mark.filterwarnings(
        "ignore:'asyncio.iscoroutinefunction' is deprecated:DeprecationWarning"
    ),
]

LIMIT = "2 per minute"
PER_TOKEN_SETTING = "OPAL_CLIENT_LOAD_LIMIT_PER_TOKEN_NOTATION"


def _server(notation: str | None, *, with_keys: bool, per_token: str | None = None) -> OpalServer:
    return OpalServer(
        init_policy_watcher=False,
        init_publisher=False,
        broadcaster_uri=None,
        enable_jwks_endpoint=False,
        signer=_signer(with_keys=with_keys),
        loadlimit_notation=notation,
        loadlimit_per_token_notation=per_token,
    )


def _client(notation: str | None, *, with_keys: bool, per_token: str | None = None) -> TestClient:
    return TestClient(_server(notation, with_keys=with_keys, per_token=per_token).app)


@pytest.fixture
def logs(monkeypatch: pytest.MonkeyPatch) -> Iterator[CapturedLogs]:
    """What the test's server logs.

    Building an OpalServer runs configure_logs(), which removes every
    loguru sink, the capturing ones too, and replaces the stdlib root
    handlers, caplog's too; the server's log setup is not what is tested
    here.
    """
    monkeypatch.setattr("opal_server.server.configure_logs", lambda: None)
    with capture_logs() as captured:
        yield captured


def _naming_a_load_limit_setting(logs: CapturedLogs, level: str) -> list[str]:
    """The messages logged at ``level`` that name either load limit setting."""
    records = [json.loads(line)["record"] for line in logs.serialized]
    return [
        r["message"]
        for r in records
        if r["level"]["name"] == level and "OPAL_CLIENT_LOAD_LIMIT" in r["message"]
    ]


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _with_a_client_token() -> dict[str, str]:
    """A fresh client token each call, so each request is its own caller."""
    return _bearer(_token(peer_type="client"))


def _statuses(client: TestClient, headers: dict[str, str], times: int) -> list[int]:
    return [client.get("/loadlimit", headers=headers).status_code for _ in range(times)]


async def _ws_handshake_status(host: str) -> int:
    """The status a client's ``/ws`` handshake gets: 101 when it connects."""
    headers = [get_authorization_header(_token(peer_type="client"))]
    try:
        async with websockets.connect(f"ws://{host}/ws", additional_headers=headers) as peer:
            assert peer.response is not None
            return peer.response.status_code
    except websockets.InvalidStatus as refused:
        return refused.response.status_code


@pytest.mark.parametrize("per_token", [None, "1 per minute"])
def test_without_a_token_the_route_answers_401_before_the_limit_counts_it(
    per_token: str | None,
) -> None:
    client = _client(LIMIT, with_keys=True, per_token=per_token)

    without_a_token = [client.get("/loadlimit").status_code for _ in range(10)]
    with_a_bad_token = client.get(
        "/loadlimit", headers={"Authorization": "Bearer not-a-token"}
    ).status_code

    assert without_a_token == [401] * 10
    assert with_a_bad_token == 401
    assert client.get("/loadlimit", headers=_with_a_client_token()).status_code == 200


def test_with_a_token_the_route_is_rate_limited_across_callers() -> None:
    client = _client(LIMIT, with_keys=True)
    statuses = [
        client.get("/loadlimit", headers=_with_a_client_token()).status_code for _ in range(3)
    ]
    assert statuses == [200, 200, 429]


def test_with_authentication_off_the_route_is_rate_limited_without_a_token() -> None:
    client = _client(LIMIT, with_keys=False)
    assert [client.get("/loadlimit").status_code for _ in range(3)] == [200, 200, 429]


def test_without_a_limit_or_authentication_the_route_always_answers() -> None:
    client = _client(None, with_keys=False)
    assert {client.get("/loadlimit").status_code for _ in range(10)} == {200}


def test_without_a_limit_and_with_authentication_on_the_route_needs_a_token() -> None:
    client = _client(None, with_keys=True)
    assert client.get("/loadlimit").status_code == 401
    assert {
        client.get("/loadlimit", headers=_with_a_client_token()).status_code for _ in range(10)
    } == {200}


def test_a_per_token_limit_keeps_one_token_from_using_up_the_shared_limit() -> None:
    client = _client("4 per minute", with_keys=True, per_token="2 per minute")
    token_a, token_b, token_c = (_with_a_client_token() for _ in range(3))

    # The per-token limit is checked first, and a request it refuses is not
    # counted by the shared limit: however often A asks past its own limit,
    # B still gets the rest of the shared limit, which only then is used up.
    assert _statuses(client, token_a, 10) == [200, 200] + [429] * 8
    assert _statuses(client, token_b, 2) == [200, 200]
    assert _statuses(client, token_c, 1) == [429]


def test_a_per_token_limit_without_a_shared_limit_limits_each_token() -> None:
    client = _client(None, with_keys=True, per_token="2 per minute")
    token_a, token_b = _with_a_client_token(), _with_a_client_token()

    assert _statuses(client, token_a, 3) == [200, 200, 429]
    assert _statuses(client, token_b, 2) == [200, 200]


def test_one_token_spelled_with_and_without_base64_padding_is_one_caller() -> None:
    client = _client(None, with_keys=True, per_token="1 per minute")
    token = _token(peer_type="client")
    signature = token.rsplit(".", 1)[1]
    padded = token + "=" * (-len(signature) % 4)
    assert padded != token, "the test needs a signature that base64 pads"

    # The verifier accepts the padded spelling too (the first request passes);
    # the bare one is then that token's second request.
    assert _statuses(client, _bearer(padded), 1) == [200]
    assert _statuses(client, _bearer(token), 1) == [429]


def test_a_request_the_per_token_limit_refuses_is_logged_without_its_token(
    logs: CapturedLogs, caplog: pytest.LogCaptureFixture
) -> None:
    client = _client(None, with_keys=True, per_token="1 per minute")
    token = _token(peer_type="client")

    with caplog.at_level(logging.WARNING, logger="slowapi"):
        assert _statuses(client, _bearer(token), 2) == [200, 429]

    # The limiter logs each refusal with the key it counted the request under.
    refusals = [r.getMessage() for r in caplog.records if r.name == "slowapi"]
    assert len(refusals) == 1
    assert token not in "\n".join(refusals)
    assert token not in logs.combined


def test_with_authentication_off_a_per_token_limit_has_no_effect() -> None:
    client = _client(LIMIT, with_keys=False, per_token="1 per minute")
    assert _statuses(client, {}, 3) == [200, 200, 429]


@pytest.mark.parametrize(
    ("setting", "notation", "per_token"),
    [
        ("OPAL_CLIENT_LOAD_LIMIT_NOTATION", "not a limit", None),
        (PER_TOKEN_SETTING, LIMIT, "two per minute"),
        (PER_TOKEN_SETTING, None, "two per minute"),
    ],
)
@pytest.mark.parametrize("with_keys", [True, False])
def test_a_notation_the_limiter_cannot_read_stops_the_start(
    logs: CapturedLogs,
    setting: str,
    notation: str | None,
    per_token: str | None,
    *,
    with_keys: bool,
) -> None:
    with pytest.raises(ValueError, match=setting):
        _client(notation, with_keys=with_keys, per_token=per_token)

    errors = _naming_a_load_limit_setting(logs, "ERROR")
    assert len(errors) == 1
    assert setting in errors[0]


@pytest.mark.parametrize("per_token", [None, ""])
def test_a_shared_limit_with_authentication_on_and_no_per_token_limit_warns_once(
    logs: CapturedLogs, per_token: str | None
) -> None:
    # A worker builds its app once, then starts it and serves from it: one
    # WARNING, however many requests the worker answers or refuses.
    with _client(LIMIT, with_keys=True, per_token=per_token) as client:
        assert _statuses(client, _with_a_client_token(), 3) == [200, 200, 429]

    warnings = _naming_a_load_limit_setting(logs, "WARNING")
    assert len(warnings) == 1
    assert PER_TOKEN_SETTING in warnings[0]
    assert "OPAL_CLIENT_LOAD_LIMIT_NOTATION" in warnings[0]


@pytest.mark.parametrize(
    ("notation", "with_keys", "per_token"),
    [
        (LIMIT, True, "1 per minute"),
        (LIMIT, False, None),
        (LIMIT, False, "1 per minute"),
        (None, True, None),
        ("", True, None),
        (None, True, "1 per minute"),
        (None, False, "1 per minute"),
    ],
)
def test_no_warning_in_any_other_configuration(
    logs: CapturedLogs, notation: str | None, per_token: str | None, *, with_keys: bool
) -> None:
    with _client(notation, with_keys=with_keys, per_token=per_token) as client:
        client.get("/loadlimit", headers=_with_a_client_token())

    assert _naming_a_load_limit_setting(logs, "WARNING") == []


@pytest.mark.asyncio
async def test_ws_itself_is_not_limited() -> None:
    server = _server("1 per minute", with_keys=True)
    async with _serving(server.app) as host:
        async with httpx.AsyncClient(base_url=f"http://{host}") as http:
            first = await http.get("/loadlimit", headers=_with_a_client_token())
            second = await http.get("/loadlimit", headers=_with_a_client_token())
        handshakes = [await _ws_handshake_status(host) for _ in range(5)]

    # The route's limit is used up; /ws still takes every client.
    assert [first.status_code, second.status_code] == [200, 429]
    assert handshakes == [101] * 5
