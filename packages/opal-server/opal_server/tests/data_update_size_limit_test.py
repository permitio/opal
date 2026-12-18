"""``OPAL_DATA_UPDATE_MAX_BYTES``: how big a data update a data source may
publish.

A data update goes to every subscriber of its topics in one websocket
message, and opal-client takes messages of at most 1 MiB by default
(``OPAL_PUBSUB_MAX_MESSAGE_BYTES``): a client drops its connection and
reloads all its data rather than take a bigger one. The setting covers
``POST /data/config``, ``POST /scopes/{scope_id}/data/update`` and ``/ws``
publishes of a ``datasource`` token without an ``allowed_scopes`` claim (or
any peer with authentication off), counting what is published as compact
JSON.

It is off (0) by default, and the server publishes an update of any size as
before; one bigger than 983040 bytes (what fits a default client) gets a
WARNING naming its size and both settings, and the server logs a WARNING at
startup that the setting is off. When set, a bigger update is refused: 413
on the routes, the connection closed on ``/ws``, with a WARNING; nothing is
published.
"""

import json
from typing import Any, Dict, List, Optional, Tuple

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opal_common.schemas.data import ServerDataSourceConfig
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.topics.publisher import TopicPublisher
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.data.api import init_data_updates_router
from opal_server.data.data_update_publisher import DataUpdatePublisher
from opal_server.server import OpalServer
from opal_server.tests.scope_routes_allowed_scopes_test import (  # noqa: F401
    _isolated,
    _Server,
)
from opal_server.tests.scoped_topic_subscriptions_test import (
    _publish,
    _pubsub,
    _pubsub_without_auth,
    _token,
)
from opal_server.tests.token_route_master_token_test import _signer
from opal_server.tests.ws_publish_size_test import _accepted, _connected_peers, _refused

pytestmark = pytest.mark.filterwarnings(
    "ignore:The `copy` method is deprecated:DeprecationWarning"
)

FITS_A_DEFAULT_CLIENT = 983040
_OVERSIZED = "A data update on topics"
_REFUSED = "Refused a data update on topics"
_HEADERS = {"Authorization": "Bearer token"}


class _Authenticator:
    def __init__(self, claims: Optional[Dict[str, Any]]) -> None:
        self.enabled = claims is not None
        self._claims = claims or {}

    def __call__(self) -> Dict[str, Any]:
        return dict(self._claims)


class _Recorder(TopicPublisher):
    def __init__(self) -> None:
        super().__init__()
        self.published: List[Tuple[List[str], Any]] = []

    async def publish(self, topics, data=None) -> None:
        self.published.append((sorted(topics), data))


def _update(inline_bytes: int) -> dict:
    """A data update whose one entry carries ``inline_bytes`` of inline
    data."""
    return {
        "entries": [
            {
                "url": "",
                "topics": ["policy_data"],
                "dst_path": "/x",
                "data": {"pad": "x" * inline_bytes},
            }
        ],
        "reason": "test",
    }


def _published_size(update: dict) -> int:
    """What the server publishes for ``update``, as compact JSON."""
    recorder = _Recorder()
    _post(update, recorder=recorder)
    [(_, data)] = recorder.published
    return len(json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode())


def _post(update: dict, auth: bool = True, recorder: Optional[_Recorder] = None):
    """POST /data/config with a datasource token, or with authentication
    off."""
    recorder = recorder if recorder is not None else _Recorder()
    app = FastAPI()
    app.include_router(
        init_data_updates_router(
            DataUpdatePublisher(recorder),
            ServerDataSourceConfig(config={"entries": []}),
            _Authenticator({"peer_type": "datasource"} if auth else None),
        )
    )
    response = TestClient(app).post(
        opal_server_config.DATA_CONFIG_ROUTE, json=update, headers=_HEADERS
    )
    return response, recorder


def _sized(target: int) -> dict:
    """An update the server publishes as exactly ``target`` bytes."""
    overhead = _published_size(_update(0))
    return _update(target - overhead)


@pytest.fixture
def max_bytes(monkeypatch):
    def set_max(value: int) -> None:
        monkeypatch.setattr(opal_server_config, "DATA_UPDATE_MAX_BYTES", value)

    set_max(0)
    return set_max


# --- off: published as before, with a warning past what fits a default client ---


@pytest.mark.usefixtures("max_bytes")
def test_off_an_update_that_fits_a_default_client_is_published_quietly():
    update = _sized(FITS_A_DEFAULT_CLIENT)
    with capture_records() as logs:
        response, recorder = _post(update)
    assert response.status_code == 200
    assert len(recorder.published) == 1
    assert not starting_with(logs.emitted, _OVERSIZED)


@pytest.mark.usefixtures("max_bytes")
def test_off_a_bigger_update_is_published_with_a_warning():
    update = _sized(FITS_A_DEFAULT_CLIENT + 1)
    with capture_records() as logs:
        response, recorder = _post(update)
    assert response.status_code == 200
    assert len(recorder.published) == 1
    [line] = starting_with(logs.emitted, _OVERSIZED)
    assert line["level"].name == "WARNING"
    message = line["message"]
    assert f"{FITS_A_DEFAULT_CLIENT + 1} bytes" in message
    assert "OPAL_DATA_UPDATE_MAX_BYTES" in message
    assert "OPAL_PUBSUB_MAX_MESSAGE_BYTES" in message
    assert "xxxxxxxx" not in message


# --- on: refused past the limit -----------------------------------------------


def test_on_an_update_of_the_limit_is_published(max_bytes):
    max_bytes(5000)
    response, recorder = _post(_sized(5000))
    assert response.status_code == 200
    assert len(recorder.published) == 1


@pytest.mark.parametrize("auth", [True, False], ids=["datasource", "auth off"])
def test_on_a_bigger_update_is_refused_with_413(max_bytes, auth):
    max_bytes(5000)
    update = _sized(5001)
    with capture_records() as logs:
        response, recorder = _post(update, auth=auth)
    assert response.status_code == 413
    assert recorder.published == []
    detail = response.json()["detail"]
    assert "5001 bytes" in detail
    assert "5000" in detail
    assert "OPAL_DATA_UPDATE_MAX_BYTES" in detail
    [line] = starting_with(logs.emitted, _REFUSED)
    assert line["level"].name == "WARNING"


def test_on_a_scope_data_update_is_refused_with_413(tmp_path, max_bytes):
    max_bytes(5000)
    server = _Server(tmp_path, {"peer_type": "datasource"})

    small = server.client.post(
        "/scopes/acme/data/update", json=_update(10), headers=_HEADERS
    )
    big = server.client.post(
        "/scopes/acme/data/update", json=_update(6000), headers=_HEADERS
    )

    assert small.status_code == 200
    assert big.status_code == 413
    assert "OPAL_DATA_UPDATE_MAX_BYTES" in big.json()["detail"]
    assert len(server.pubsub.published) == 1


# --- /ws ------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", [True, False], ids=["datasource", "auth off"])
async def test_on_a_bigger_ws_publish_is_refused(max_bytes, auth):
    max_bytes(5000)
    pubsub = _pubsub() if auth else _pubsub_without_auth()
    token = _token(peer_type="datasource")
    with capture_records() as logs:
        async with _connected_peers(pubsub, token, ["policy_data"]) as (
            listener,
            publisher,
        ):
            await _accepted(listener, publisher, "policy_data", "x" * 4998)
            await _refused(publisher, "policy_data", "x" * 4999)
            await _publish(pubsub, "sentinel")
            assert await listener.topics_up_to("sentinel") == ["sentinel"]
    [line] = starting_with(logs.emitted, _REFUSED)
    assert "5001 bytes" in line["message"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("max_bytes")
async def test_off_a_big_ws_publish_goes_out_with_a_warning():
    pubsub = _pubsub()
    token = _token(peer_type="datasource")
    with capture_records() as logs:
        async with _connected_peers(pubsub, token, ["policy_data"]) as (
            listener,
            publisher,
        ):
            await _accepted(
                listener, publisher, "policy_data", "x" * FITS_A_DEFAULT_CLIENT
            )
    [line] = starting_with(logs.emitted, _OVERSIZED)
    assert f"{FITS_A_DEFAULT_CLIENT + 2} bytes" in line["message"]


# --- the setting ----------------------------------------------------------------


def test_the_setting_is_off_by_default(monkeypatch):
    monkeypatch.delenv("OPAL_DATA_UPDATE_MAX_BYTES", raising=False)
    assert OpalServerConfig(prefix="OPAL_").DATA_UPDATE_MAX_BYTES == 0


def _start_server(monkeypatch) -> List[str]:
    """Start the real server app; the startup log's messages."""
    monkeypatch.setattr("opal_server.server.configure_logs", lambda: None)
    with capture_records() as logs:
        OpalServer(
            init_policy_watcher=False,
            init_publisher=False,
            broadcaster_uri=None,
            enable_jwks_endpoint=False,
            signer=_signer(with_keys=False),
        )
    return [r["message"] for r in logs.emitted if r["level"].name == "WARNING"]


def test_off_the_server_warns_at_startup(monkeypatch, max_bytes):
    [line] = [
        m for m in _start_server(monkeypatch) if "OPAL_DATA_UPDATE_MAX_BYTES" in m
    ]
    assert "983040" in line


def test_on_the_server_does_not_warn_at_startup(monkeypatch, max_bytes):
    max_bytes(FITS_A_DEFAULT_CLIENT)
    assert not [
        m for m in _start_server(monkeypatch) if "OPAL_DATA_UPDATE_MAX_BYTES" in m
    ]
