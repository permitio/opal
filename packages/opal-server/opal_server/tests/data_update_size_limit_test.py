"""``OPAL_DATA_UPDATE_MAX_BYTES``: how big a data update a data source may publish.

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
from typing import TYPE_CHECKING, Any, cast, override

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
from opal_server.tests import scope_routes_allowed_scopes_test
from opal_server.tests.scope_fakes import FixedClaimsAuthenticator as _Authenticator
from opal_server.tests.scope_routes_allowed_scopes_test import _Server
from opal_server.tests.scoped_topic_subscriptions_test import (
    _publish,
    _pubsub,
    _pubsub_without_auth,
    _token,
)
from opal_server.tests.token_route_master_token_test import _signer
from opal_server.tests.ws_publish_size_test import _accepted, _connected_peers, _refused

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    import httpx
    from opal_common.authentication.deps import JWTAuthenticator

pytestmark = [
    pytest.mark.filterwarnings("ignore:The `copy` method is deprecated:DeprecationWarning"),
    # server.py registers its startup and shutdown callbacks with on_event,
    # which FastAPI deprecates; building a server here is not what is tested.
    pytest.mark.filterwarnings(r"ignore:\s*on_event is deprecated:DeprecationWarning"),
]

# The scope route tests' autouse fixture: pytest applies it to the tests here too.
_isolated = scope_routes_allowed_scopes_test._isolated

FITS_A_DEFAULT_CLIENT = 983040
_OVERSIZED = "A data update on topics"
_REFUSED = "Refused a data update on topics"
_HEADERS = {"Authorization": "Bearer token"}


class _Recorder(TopicPublisher):
    def __init__(self) -> None:
        super().__init__()
        self.published: list[tuple[list[str], Any]] = []

    @override
    async def publish(self, topics: list[str], data: object = None) -> None:
        self.published.append((sorted(topics), data))


def _update(inline_bytes: int) -> dict[str, Any]:
    """A data update whose one entry carries ``inline_bytes`` of inline data."""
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


def _on_topics(inline_bytes: dict[str, int]) -> dict[str, Any]:
    """A data update with an entry on each topic of ``inline_bytes``.

    Each entry is at ``/<topic>``, carrying that many bytes of inline data.
    """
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


def _dst_paths_by_topics(
    published: list[tuple[list[str], Any]],
) -> list[tuple[list[str], list[str]]]:
    """Each publish's topics and the destinations of the entries it holds."""
    return sorted(
        (topics, [entry["dst_path"] for entry in data["entries"]]) for topics, data in published
    )


def _published_size(update: dict[str, Any]) -> int:
    """What the server publishes for ``update``, as compact JSON."""
    recorder = _Recorder()
    _post(update, recorder=recorder)
    [(_, data)] = recorder.published
    return len(json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode())


def _post(
    update: dict[str, Any], *, auth: bool = True, recorder: _Recorder | None = None
) -> tuple[httpx.Response, _Recorder]:
    """POST /data/config with a datasource token, or with authentication off."""
    recorder = recorder if recorder is not None else _Recorder()
    app = FastAPI()
    app.include_router(
        init_data_updates_router(
            DataUpdatePublisher(recorder),
            ServerDataSourceConfig(config={"entries": []}),
            cast("JWTAuthenticator", _Authenticator({"peer_type": "datasource"} if auth else None)),
        )
    )
    # ty cannot tell which httpx starlette's TestClient is built on: httpx here.
    response = cast(
        "httpx.Response",
        TestClient(app).post(opal_server_config.DATA_CONFIG_ROUTE, json=update, headers=_HEADERS),
    )
    return response, recorder


def _sized(target: int) -> dict[str, Any]:
    """An update the server publishes as exactly ``target`` bytes."""
    overhead = _published_size(_update(0))
    return _update(target - overhead)


def _load(monkeypatch: pytest.MonkeyPatch, value: int | None) -> None:
    """Set ``OPAL_DATA_UPDATE_MAX_BYTES`` to ``value`` (None: unset it).

    The server gets the setting as it reads it from the environment.
    """
    if value is None:
        monkeypatch.delenv("OPAL_DATA_UPDATE_MAX_BYTES", raising=False)
    else:
        monkeypatch.setenv("OPAL_DATA_UPDATE_MAX_BYTES", str(value))
    loaded = OpalServerConfig(prefix="OPAL_").DATA_UPDATE_MAX_BYTES
    monkeypatch.setattr(opal_server_config, "DATA_UPDATE_MAX_BYTES", loaded)


@pytest.fixture
def unset(monkeypatch: pytest.MonkeyPatch) -> None:
    _load(monkeypatch, None)


@pytest.fixture
def max_bytes(monkeypatch: pytest.MonkeyPatch) -> Callable[[int], None]:
    def set_max(value: int) -> None:
        _load(monkeypatch, value)

    set_max(0)
    return set_max


# --- the default: refused past what fits a default client -----------------------


@pytest.mark.usefixtures("unset")
def test_by_default_an_update_that_fits_a_default_client_is_published_quietly() -> None:
    update = _sized(FITS_A_DEFAULT_CLIENT)
    with capture_records() as logs:
        response, recorder = _post(update)
    assert response.status_code == 200
    assert len(recorder.published) == 1
    assert not starting_with(logs.emitted, _OVERSIZED)
    assert not starting_with(logs.emitted, _REFUSED)


@pytest.mark.usefixtures("unset")
@pytest.mark.parametrize("auth", [True, False], ids=["datasource", "auth off"])
def test_by_default_a_bigger_update_is_refused_with_413(*, auth: bool) -> None:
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
async def test_by_default_a_bigger_ws_publish_is_refused() -> None:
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
def test_at_0_an_update_that_fits_a_default_client_is_published_quietly() -> None:
    update = _sized(FITS_A_DEFAULT_CLIENT)
    with capture_records() as logs:
        response, recorder = _post(update)
    assert response.status_code == 200
    assert len(recorder.published) == 1
    assert not starting_with(logs.emitted, _OVERSIZED)


@pytest.mark.usefixtures("max_bytes")
def test_at_0_a_bigger_update_is_published_with_a_warning() -> None:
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


def test_on_an_update_of_the_limit_is_published(max_bytes: Callable[[int], None]) -> None:
    max_bytes(5000)
    response, recorder = _post(_sized(5000))
    assert response.status_code == 200
    assert len(recorder.published) == 1


@pytest.mark.parametrize("auth", [True, False], ids=["datasource", "auth off"])
def test_on_a_bigger_update_is_refused_with_413(
    max_bytes: Callable[[int], None], *, auth: bool
) -> None:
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


# --- an update on several topics: each topic's part ------------------------------


def test_on_an_update_whose_parts_fit_is_published_though_the_whole_does_not(
    max_bytes: Callable[[int], None],
) -> None:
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
    max_bytes: Callable[[int], None], inline_bytes: dict[str, int], *, auth: bool
) -> None:
    """An update with a part too big gets a 413 naming that part's size, and nothing is published.

    413 naming the size of the part that is too big; the WARNING names
    its topics, not the others'. Both orders: a part checked only as it is
    published, or only the first part checked, publishes the small part
    first; only the last part checked misses the big one first.
    """
    too_big = _published_size(_on_topics({"y": 6000}))
    max_bytes(5000)

    with capture_records() as logs:
        response, recorder = _post(_on_topics(inline_bytes), auth=auth)

    assert response.status_code == 413
    assert recorder.published == []
    assert f"{too_big} bytes" in response.json()["detail"]
    [line] = starting_with(logs.emitted, _REFUSED)
    assert line["message"].startswith(f"{_REFUSED} ['y']: it is {too_big} bytes")


def test_on_entries_under_one_parent_topic_are_held_to_the_limit_together(
    max_bytes: Callable[[int], None],
) -> None:
    """The parent topic is sent every entry under it: its part is the whole update."""
    max_bytes(5000)
    update = _on_topics({"policy_data/users": 3000, "policy_data/groups": 3000})

    with capture_records() as logs:
        response, recorder = _post(update)

    assert response.status_code == 413
    assert recorder.published == []
    [line] = starting_with(logs.emitted, _REFUSED)
    assert line["message"].startswith(f"{_REFUSED} ['policy_data']: ")


def test_on_a_scope_data_update_holds_each_topic_s_part_to_the_limit(
    tmp_path: Path, max_bytes: Callable[[int], None]
) -> None:
    max_bytes(5000)
    server = _Server(tmp_path, {"peer_type": "datasource"})
    assert server.pubsub is not None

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
    assert "OPAL_DATA_UPDATE_MAX_BYTES" in too_big.json()["detail"]
    assert len(server.pubsub.published) == 2


# --- /ws ------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", [True, False], ids=["datasource", "auth off"])
async def test_on_a_bigger_ws_publish_is_refused(
    max_bytes: Callable[[int], None], *, auth: bool
) -> None:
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
async def test_at_0_a_big_ws_publish_goes_out_with_a_warning() -> None:
    pubsub = _pubsub()
    token = _token(peer_type="datasource")
    with capture_records() as logs:
        async with _connected_peers(pubsub, token, ["policy_data"]) as (
            listener,
            publisher,
        ):
            await _accepted(listener, publisher, "policy_data", "x" * FITS_A_DEFAULT_CLIENT)
    [line] = starting_with(logs.emitted, _OVERSIZED)
    assert f"{FITS_A_DEFAULT_CLIENT + 2} bytes" in line["message"]


# --- at startup -----------------------------------------------------------------


def _start_server(monkeypatch: pytest.MonkeyPatch) -> list[str]:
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
def test_at_0_the_server_warns_at_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    [line] = [m for m in _start_server(monkeypatch) if "OPAL_DATA_UPDATE_MAX_BYTES" in m]
    assert "983040" in line


@pytest.mark.usefixtures("unset")
def test_by_default_the_server_does_not_warn_at_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    assert not [m for m in _start_server(monkeypatch) if "OPAL_DATA_UPDATE_MAX_BYTES" in m]


def test_set_the_server_does_not_warn_at_startup(
    monkeypatch: pytest.MonkeyPatch, max_bytes: Callable[[int], None]
) -> None:
    max_bytes(5000)
    assert not [m for m in _start_server(monkeypatch) if "OPAL_DATA_UPDATE_MAX_BYTES" in m]
