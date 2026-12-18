"""PUT /scopes with data too big for ``OPAL_DATA_UPDATE_MAX_BYTES`` leaves no
state behind.

PUT /scopes stores the scope, publishes its data entries to the scope's
connected clients, and asks the leaders to sync it. When the data update is
bigger than ``OPAL_DATA_UPDATE_MAX_BYTES`` allows, the request is refused
with 413 before anything is stored or published, so a retry with smaller
data is handled as a first request: the scope is stored, its data published
and its sync requested.
"""

import pytest
from opal_server.config import opal_server_config
from opal_server.tests.scope_routes_allowed_scopes_test import (  # noqa: F401
    _isolated,
    _Server,
)

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

_HEADERS = {"Authorization": "Bearer token"}
SCOPE_ID = "newscope"


def _body(pad: int) -> dict:
    return {
        "scope_id": SCOPE_ID,
        "policy": {
            "source_type": "git",
            "url": "https://git.example.test/policy.git",
            "auth": {"auth_type": "none"},
            "branch": "main",
            "directories": ["."],
            "extensions": [".rego"],
            "manifest": ".manifest",
            "poll_updates": False,
        },
        "data": {
            "entries": [
                {
                    "url": "",
                    "topics": ["policy_data"],
                    "dst_path": "/x",
                    "data": {"pad": "x" * pad},
                }
            ]
        },
    }


def _published(server) -> list:
    return [topics for topics, _ in server.pubsub.published]


def _data_published(server) -> bool:
    return any(
        isinstance(topics, list) and any(":data:" in t for t in topics)
        for topics in _published(server)
    )


def _sync_requested(server) -> bool:
    return opal_server_config.POLICY_REPO_WEBHOOK_TOPIC in _published(server)


@pytest.fixture
def max_bytes(monkeypatch):
    monkeypatch.setattr(opal_server_config, "DATA_UPDATE_MAX_BYTES", 5000)


@pytest.mark.usefixtures("max_bytes")
def test_too_big_data_is_refused_before_anything_is_stored(tmp_path):
    server = _Server(tmp_path, {"peer_type": "datasource"})

    response = server.client.put("/scopes", json=_body(6000), headers=_HEADERS)

    assert response.status_code == 413
    assert "OPAL_DATA_UPDATE_MAX_BYTES" in response.json()["detail"]
    assert server.untouched()


@pytest.mark.usefixtures("max_bytes")
def test_a_retry_with_smaller_data_is_handled_as_a_first_request(tmp_path):
    server = _Server(tmp_path, {"peer_type": "datasource"})
    refused = server.client.put("/scopes", json=_body(6000), headers=_HEADERS)

    retried = server.client.put("/scopes", json=_body(100), headers=_HEADERS)

    assert (refused.status_code, retried.status_code) == (413, 201)
    assert SCOPE_ID in server.store.records
    assert _data_published(server)
    assert _sync_requested(server)


@pytest.mark.usefixtures("max_bytes")
def test_data_within_the_limit_is_stored_published_and_synced(tmp_path):
    server = _Server(tmp_path, {"peer_type": "datasource"})

    response = server.client.put("/scopes", json=_body(100), headers=_HEADERS)

    assert response.status_code == 201
    assert _data_published(server)
    assert _sync_requested(server)


def test_with_the_limit_off_big_data_is_stored_and_published(tmp_path, monkeypatch):
    monkeypatch.setattr(opal_server_config, "DATA_UPDATE_MAX_BYTES", 0)
    server = _Server(tmp_path, {"peer_type": "datasource"})

    response = server.client.put("/scopes", json=_body(6000), headers=_HEADERS)

    assert response.status_code == 201
    assert _data_published(server)
    assert _sync_requested(server)
