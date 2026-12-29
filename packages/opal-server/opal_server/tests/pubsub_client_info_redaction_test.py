"""Client info lists open connections and their own topics, and masks sensitive query values.

``/pubsub_client_info`` reports each connected client's websocket query
params. Values of keys OPAL's log redaction masks (``is_sensitive_name``,
e.g. a ``?token=`` or ``?client_secret=`` on a client's pubsub URL) must be
masked; other params and the key names are reported as before.
"""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastapi_websocket_pubsub.event_notifier import ALL_TOPICS
from opal_server.pubsub import OPAL_CLIENT_INFO_CLIENT_ID, ClientTracker, current_client
from opal_server.tests.scoped_topic_subscriptions_test import _pubsub_without_auth
from starlette.datastructures import QueryParams

FAKE_TOKEN = "FAKE-KEY-123"
FAKE_API_KEY = "FAKE-KEY-456"
QUERY = (
    f"{OPAL_CLIENT_INFO_CLIENT_ID}=fake-client&token={FAKE_TOKEN}"
    f"&API_KEY={FAKE_API_KEY}&region=eu-1"
)
EXPECTED_PARAMS = {
    OPAL_CLIENT_INFO_CLIENT_ID: "fake-client",
    "token": "***",
    "API_KEY": "***",
    "region": "eu-1",
}


def test_client_tracker_masks_sensitive_query_params() -> None:
    tracker = ClientTracker()

    with tracker.new_client("10.0.0.1", 4242, QueryParams(QUERY)) as client_info:
        assert client_info.client_id == "fake-client"
        assert client_info.query_params == EXPECTED_PARAMS
        for value in (FAKE_TOKEN, FAKE_API_KEY):
            assert value not in repr(client_info)


#: Parameter names masked by the rule OPAL's log redaction uses: a name that
#: ends in a secret word, with ``-`` read as ``_`` and in any case.
SECRET_WORD_PARAMS = [
    "access-token",
    "client_secret",
    "refresh_token",
    "X-Amz-Security-Token",
    "X-Amz-Signature",
    "x-api-key",
]


def test_client_tracker_masks_query_params_whose_names_end_in_a_secret_word() -> None:
    values = {name: f"FAKE-VALUE-{index}" for index, name in enumerate(SECRET_WORD_PARAMS)}
    query = "&".join(f"{name}={value}" for name, value in values.items())
    tracker = ClientTracker()

    with tracker.new_client("10.0.0.1", 4242, QueryParams(f"{query}&region=eu-1")) as client_info:
        assert client_info.query_params == {
            **dict.fromkeys(SECRET_WORD_PARAMS, "***"),
            "region": "eu-1",
        }
        for value in values.values():
            assert value not in repr(client_info)


@pytest.mark.parametrize("name", ["keyword", "monkey", "author", "tokens_count"])
def test_client_tracker_keeps_query_params_that_only_contain_a_secret_word(name: str) -> None:
    tracker = ClientTracker()

    with tracker.new_client("10.0.0.1", 4242, QueryParams(f"{name}=v")) as client_info:
        assert client_info.query_params == {name: "v"}


def _fail_a_connection(tracker: ClientTracker) -> None:
    with tracker.new_client("10.0.0.1", 4242, QueryParams(QUERY)):
        msg = "the broadcast backbone is down"
        raise ConnectionError(msg)


@pytest.mark.asyncio
async def test_the_broadcasters_subscription_is_not_listed_as_a_clients_topic() -> None:
    """The broadcaster subscribes to ALL_TOPICS in the task of a worker's first client."""
    tracker = ClientTracker()

    with tracker.new_client("10.0.0.1", 4242, QueryParams(QUERY)) as client_info:
        mark = current_client.set(client_info)
        try:
            await tracker.on_subscribe("client", ["policy_data", "k1"])
            await tracker.on_subscribe("broadcaster", ALL_TOPICS)
            await tracker.on_unsubscribe("client", "k1")
            await tracker.on_unsubscribe("broadcaster", ALL_TOPICS)
        finally:
            current_client.reset(mark)

        assert client_info.subscribed_topics == {"policy_data"}


def test_a_connection_that_fails_is_not_listed() -> None:
    """Nor does it take with it the client's other connection, which shares its record."""
    tracker = ClientTracker()

    with pytest.raises(ConnectionError):
        _fail_a_connection(tracker)
    assert tracker.clients() == {}

    with tracker.new_client("10.0.0.1", 4243, QueryParams(QUERY)):
        with pytest.raises(ConnectionError):
            _fail_a_connection(tracker)
        assert tracker.clients().keys() == {"fake-client"}
    assert tracker.clients() == {}


def test_pubsub_client_info_route_masks_sensitive_query_params() -> None:
    pubsub = _pubsub_without_auth()
    app = FastAPI()
    app.include_router(pubsub.api_router)
    client = TestClient(app)

    with pubsub.client_tracker.new_client("10.0.0.1", 4242, QueryParams(QUERY)):
        response = client.get("/pubsub_client_info")

    assert response.status_code == 200
    assert response.json()["fake-client"]["query_params"] == EXPECTED_PARAMS
    for value in (FAKE_TOKEN, FAKE_API_KEY):
        assert value not in response.text
