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

It is 983040 bytes by default, what fits a default client. A bigger update
is refused: 413 on the routes, the connection closed on ``/ws``, with a
WARNING; nothing is published. 0 turns it off: the server publishes an
update of any size, one bigger than 983040 bytes gets a WARNING naming its
size and both settings, and the server logs a WARNING at startup that the
setting is off.

The routes send each topic only the update's entries on it (an entry on
``a/b`` is on ``a`` as well), and hold each such part to the limit: an
update whose parts each fit is published, and one with a bigger part is
refused whole, with nothing published on any of its topics.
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
from opal_server.data.data_update_publisher import DataUpdatePublisher, json_size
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

pytestmark = [
    pytest.mark.filterwarnings(
        "ignore:The `copy` method is deprecated:DeprecationWarning"
    ),
    # server.py registers its startup and shutdown callbacks with on_event,
    # which FastAPI deprecates; building a server here is not what is tested.
    pytest.mark.filterwarnings(r"ignore:\s*on_event is deprecated:DeprecationWarning"),
]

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


def _on_topics(inline_bytes: Dict[str, int]) -> dict:
    """A data update with an entry on each topic of ``inline_bytes``, at
    ``/<topic>``, carrying that many bytes of inline data."""
    return {
        "entries": [
            {
                "url": "",
                "topics": [topic],
                "dst_path": f"/{topic}",
                "data": {"pad": "x" * size},
            }
            for topic, size in inline_bytes.items()
        ],
        "reason": "test",
    }


def _dst_paths_by_topics(published: List[Tuple[List[str], Any]]) -> list:
    """Each publish's topics and the destinations of the entries it holds."""
    return sorted(
        (topics, [entry["dst_path"] for entry in data["entries"]])
        for topics, data in published
    )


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


def _load(monkeypatch, value: Optional[int]) -> None:
    """Set ``OPAL_DATA_UPDATE_MAX_BYTES`` to ``value`` (None: unset it), and
    give the server the setting as it reads it from the environment."""
    if value is None:
        monkeypatch.delenv("OPAL_DATA_UPDATE_MAX_BYTES", raising=False)
    else:
        monkeypatch.setenv("OPAL_DATA_UPDATE_MAX_BYTES", str(value))
    loaded = OpalServerConfig(prefix="OPAL_").DATA_UPDATE_MAX_BYTES
    monkeypatch.setattr(opal_server_config, "DATA_UPDATE_MAX_BYTES", loaded)


@pytest.fixture
def unset(monkeypatch):
    _load(monkeypatch, None)


@pytest.fixture
def max_bytes(monkeypatch):
    def set_max(value: int) -> None:
        _load(monkeypatch, value)

    set_max(0)
    return set_max


# --- the default: refused past what fits a default client -----------------------


@pytest.mark.usefixtures("unset")
def test_by_default_an_update_that_fits_a_default_client_is_published_quietly():
    update = _sized(FITS_A_DEFAULT_CLIENT)
    with capture_records() as logs:
        response, recorder = _post(update)
    assert response.status_code == 200
    assert len(recorder.published) == 1
    assert not starting_with(logs.emitted, _OVERSIZED)
    assert not starting_with(logs.emitted, _REFUSED)


@pytest.mark.usefixtures("unset")
@pytest.mark.parametrize("auth", [True, False], ids=["datasource", "auth off"])
def test_by_default_a_bigger_update_is_refused_with_413(auth):
    update = _sized(FITS_A_DEFAULT_CLIENT + 1)
    with capture_records() as logs:
        response, recorder = _post(update, auth=auth)
    assert response.status_code == 413
    assert recorder.published == []
    detail = response.json()["detail"]
    assert f"{FITS_A_DEFAULT_CLIENT + 1} bytes" in detail
    assert f"the {FITS_A_DEFAULT_CLIENT} bytes" in detail
    assert "OPAL_DATA_UPDATE_MAX_BYTES" in detail
    [line] = starting_with(logs.emitted, _REFUSED)
    assert line["level"].name == "WARNING"


@pytest.mark.asyncio
@pytest.mark.usefixtures("unset")
async def test_by_default_a_bigger_ws_publish_is_refused():
    pubsub = _pubsub()
    token = _token(peer_type="datasource")
    # A string is published as JSON: its quotes add 2 bytes.
    fits = "x" * (FITS_A_DEFAULT_CLIENT - 2)
    with capture_records() as logs:
        async with _connected_peers(pubsub, token, ["policy_data"]) as (
            listener,
            publisher,
        ):
            await _accepted(listener, publisher, "policy_data", fits)
            await _refused(publisher, "policy_data", fits + "x")
            await _publish(pubsub, "sentinel")
            assert await listener.topics_up_to("sentinel") == ["sentinel"]
    [line] = starting_with(logs.emitted, _REFUSED)
    assert f"{FITS_A_DEFAULT_CLIENT + 1} bytes" in line["message"]
    assert not starting_with(logs.emitted, _OVERSIZED)


# --- 0: published as before, with a warning past what fits a default client -----


@pytest.mark.usefixtures("max_bytes")
def test_at_0_an_update_that_fits_a_default_client_is_published_quietly():
    update = _sized(FITS_A_DEFAULT_CLIENT)
    with capture_records() as logs:
        response, recorder = _post(update)
    assert response.status_code == 200
    assert len(recorder.published) == 1
    assert not starting_with(logs.emitted, _OVERSIZED)


@pytest.mark.usefixtures("max_bytes")
def test_at_0_a_bigger_update_is_published_with_a_warning():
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


# --- set: refused past the limit ----------------------------------------------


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


# --- an update on several topics: each topic's part ------------------------------


def test_on_an_update_whose_parts_fit_is_published_though_the_whole_does_not(
    max_bytes,
):
    max_bytes(5000)
    update = _on_topics({"x": 3000, "y": 3000})
    assert json_size(update) > 5000

    response, recorder = _post(update)

    assert response.status_code == 200
    assert _dst_paths_by_topics(recorder.published) == [
        (["x"], ["/x"]),
        (["y"], ["/y"]),
    ]


@pytest.mark.parametrize("auth", [True, False], ids=["datasource", "auth off"])
@pytest.mark.parametrize(
    "inline_bytes",
    [{"x": 10, "y": 6000}, {"y": 6000, "x": 10}],
    ids=["too big last", "too big first"],
)
def test_on_an_update_with_a_part_too_big_publishes_nothing_on_any_topic(
    max_bytes, inline_bytes, auth
):
    """413 naming the size of the part that is too big; the WARNING names
    its topics, not the others'. Both orders: a part checked only as it is
    published, or only the first part checked, publishes the small part
    first; only the last part checked misses the big one first."""
    too_big = _published_size(_on_topics({"y": 6000}))
    max_bytes(5000)

    with capture_records() as logs:
        response, recorder = _post(_on_topics(inline_bytes), auth=auth)

    assert response.status_code == 413
    assert recorder.published == []
    assert f"{too_big} bytes" in response.json()["detail"]
    [line] = starting_with(logs.emitted, _REFUSED)
    assert line["message"].startswith(f"{_REFUSED} ['y']: it is {too_big} bytes")


def test_on_entries_under_one_parent_topic_are_held_to_the_limit_together(max_bytes):
    """The parent topic is sent every entry under it: its part is the whole
    update."""
    max_bytes(5000)
    update = _on_topics({"policy_data/users": 3000, "policy_data/groups": 3000})

    with capture_records() as logs:
        response, recorder = _post(update)

    assert response.status_code == 413
    assert recorder.published == []
    [line] = starting_with(logs.emitted, _REFUSED)
    assert line["message"].startswith(f"{_REFUSED} ['policy_data']: ")


def test_on_a_scope_data_update_holds_each_topic_s_part_to_the_limit(
    tmp_path, max_bytes
):
    max_bytes(5000)
    server = _Server(tmp_path, {"peer_type": "datasource"})

    fits = server.client.post(
        "/scopes/acme/data/update",
        json=_on_topics({"x": 3000, "y": 3000}),
        headers=_HEADERS,
    )
    published = _dst_paths_by_topics(server.pubsub.published)
    too_big = server.client.post(
        "/scopes/acme/data/update",
        json=_on_topics({"x": 10, "y": 6000}),
        headers=_HEADERS,
    )

    assert fits.status_code == 200
    assert published == [(["acme:data:x"], ["/x"]), (["acme:data:y"], ["/y"])]
    assert too_big.status_code == 413
    assert len(server.pubsub.published) == 2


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
async def test_at_0_a_big_ws_publish_goes_out_with_a_warning():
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


@pytest.mark.usefixtures("unset")
def test_the_default_is_what_fits_a_default_client():
    assert opal_server_config.DATA_UPDATE_MAX_BYTES == FITS_A_DEFAULT_CLIENT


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


@pytest.mark.usefixtures("max_bytes")
def test_at_0_the_server_warns_at_startup(monkeypatch):
    [line] = [
        m for m in _start_server(monkeypatch) if "OPAL_DATA_UPDATE_MAX_BYTES" in m
    ]
    assert "983040" in line


@pytest.mark.usefixtures("unset")
def test_by_default_the_server_does_not_warn_at_startup(monkeypatch):
    assert not [
        m for m in _start_server(monkeypatch) if "OPAL_DATA_UPDATE_MAX_BYTES" in m
    ]


def test_set_the_server_does_not_warn_at_startup(monkeypatch, max_bytes):
    max_bytes(5000)
    assert not [
        m for m in _start_server(monkeypatch) if "OPAL_DATA_UPDATE_MAX_BYTES" in m
    ]
