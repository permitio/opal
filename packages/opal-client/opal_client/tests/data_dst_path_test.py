"""Where a data update may write in the policy store.

A data entry's ``dst_path`` (and, with OPAL_SPLIT_ROOT_DATA, each top-level
key of the fetched document) names a path under the store's data API. The
client refuses, with a WARNING, a path that would reach anything else: a
``.`` or ``..`` segment, one encoded with percent signs, an encoded path
separator, a second level of encoding, ``?``, ``#``, a backslash or a
control character. A refused entry is neither fetched nor stored and is
reported as not fetched; the other entries of the update are applied.

The offline-mode copy of the store's data follows OPA's write rules: a
missing parent becomes an object, a numeric segment indexes only an
existing list, within its length, and no list is ever grown to an index.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from opal_client.config import opal_client_config
from opal_client.data.dst_path import normalize_data_path
from opal_client.data.updater import DataUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_client.policy_store.opa_client import OpaStaticDataCache
from opal_common.schemas.data import DataSourceEntry, DataUpdate
from opal_common.tests.redaction_fixtures import capture_logs

TOPIC = "policy_data"

REFUSED_PATHS = [
    "/..",
    "/../policies/x",
    "users/../../policies/x",
    "/a/./b",
    "/.",
    "/%2e%2e/policies/x",
    "/%2E%2E/policies",
    "/.%2e/x",
    "/a/..%2fpolicies",
    "/a%2Fb",
    "/a%5c..%5cb",
    "/%252e%252e/x",
    "/x?y=1",
    "/x#y",
    "/a\\..\\b",
    "/a\nb",
    "/a%0ab",
    "/a\x00b",
]

ACCEPTED_PATHS = {
    "": "",
    "/": "/",
    "users": "/users",
    "/users/123": "/users/123",
    "users/john@example.com": "/users/john@example.com",
    "role_assignments/user:jo|e+1": "/role_assignments/user:jo|e+1",
    "/users//x/": "/users/x",
    "/tenants/acme%20corp": "/tenants/acme%20corp",
    "/discounts/50%": "/discounts/50%",
    "/a.b/..c/c..": "/a.b/..c/c..",
}


@pytest.mark.parametrize("path", REFUSED_PATHS)
def test_paths_that_leave_the_data_api_are_refused(path):
    with pytest.raises(ValueError, match="dst_path"):
        normalize_data_path(path)


@pytest.mark.parametrize("path, normalized", ACCEPTED_PATHS.items())
def test_paths_under_the_data_api_are_accepted(path, normalized):
    assert normalize_data_path(path) == normalized


def _updater(fetched) -> DataUpdater:
    fetcher = MagicMock()
    fetcher.handle_url = AsyncMock(return_value=fetched)
    updater = DataUpdater(
        token="client-token",
        pubsub_url="ws://localhost:1/ws",
        data_sources_config_url="http://localhost:1/data/config",
        policy_store=MockPolicyStoreClient(),
        data_fetcher=fetcher,
        data_topics=[TOPIC],
        should_send_reports=False,
    )
    updater._send_reports = AsyncMock()
    return updater


def _entry(dst_path: str, url: str) -> DataSourceEntry:
    return DataSourceEntry(url=url, topics=[TOPIC], dst_path=dst_path)


@pytest.mark.asyncio
@pytest.mark.parametrize("dst_path", ["/../policies/x", "/%2e%2e/policies", "/x?y"])
async def test_a_refused_entry_is_not_fetched_or_stored_and_others_are(dst_path):
    updater = _updater({"value": 1})
    store: MockPolicyStoreClient = updater._policy_store
    update = DataUpdate(
        entries=[
            _entry(dst_path, "https://data.example/refused"),
            _entry("/users", "https://data.example/users"),
        ]
    )

    with capture_logs() as logs:
        await updater._update_policy_data(update)

    fetched_urls = [
        call.kwargs["url"] for call in updater._data_fetcher.handle_url.await_args_list
    ]
    assert fetched_urls == ["https://data.example/users"]
    assert store._data == {"/users": {"value": 1}}
    warnings = [line for line in logs.text if "Refused data entry" in line]
    assert len(warnings) == 1
    assert "WARNING" in warnings[0]
    assert "https://data.example/refused" in warnings[0]
    reports = updater._send_reports.await_args.args[0]
    assert [(r.entry.dst_path, r.fetched, r.saved) for r in reports] == [
        (dst_path, False, False),
        ("/users", True, True),
    ]


@pytest.mark.asyncio
async def test_split_root_data_refuses_keys_that_leave_the_data_api(monkeypatch):
    monkeypatch.setattr(opal_client_config, "SPLIT_ROOT_DATA", True)
    fetched = {
        "users": [1],
        "..": {"x": 1},
        "a/../../policies": 2,
        "%2e%2e": 3,
        "": {"replaces": "the root"},
    }
    updater = _updater(fetched)
    store: MockPolicyStoreClient = updater._policy_store

    with capture_logs() as logs:
        await updater._update_policy_data(
            DataUpdate(entries=[_entry("/", "https://data.example/all")])
        )

    assert store._data == {"/users": [1]}
    assert len([line for line in logs.text if "Refused data key" in line]) == 4


def test_offline_copy_makes_objects_for_missing_parents():
    cache = OpaStaticDataCache()

    cache.set("/fresh/3000000", {"a": 1})
    cache.set("/users/123/roles", ["admin"])

    assert cache.get_data() == {
        "fresh": {"3000000": {"a": 1}},
        "users": {"123": {"roles": ["admin"]}},
    }


def test_offline_copy_indexes_existing_lists_only_within_their_length():
    cache = OpaStaticDataCache()
    cache.set("/arr", [1, 2, 3])

    cache.set("/arr/1", 9)
    cache.set("/arr/3", 4)
    with capture_logs() as logs:
        cache.set("/arr/1000000", 5)
        cache.set("/arr/x", 6)
        cache.set("/arr/1000000/deep", 7)

    assert cache.get_data() == {"arr": [1, 9, 3, 4]}
    assert len([line for line in logs.text if "WARNING" in line]) == 3


def test_offline_copy_writes_into_a_list_element():
    cache = OpaStaticDataCache()
    cache.set("/arr", [{"a": 1}])

    cache.set("/arr/0/b", 2)

    assert cache.get_data() == {"arr": [{"a": 1, "b": 2}]}
