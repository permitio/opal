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

import random
from collections.abc import Callable
from unittest.mock import AsyncMock

import pytest
from opal_client import data as client_data
from opal_client.config import opal_client_config
from opal_client.data import dst_path
from opal_client.data.dst_path import normalize_data_path
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_client.policy_store.opa_client import OpaStaticDataCache
from opal_client.tests.data_fetch_targets_test import (
    TOPIC,
    _entry_reports,
    _update,
    _updater,
)
from opal_common.schemas.data import DataSourceEntry
from opal_common.tests.redaction_fixtures import capture_logs
from opal_common.tests.work_count import counted_work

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
    "/a\x7fb",
    "/a%7Fb",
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


@pytest.fixture(autouse=True)
def _no_path_kept() -> None:
    """No test gets an answer that another one asked for."""
    dst_path._kept.cache_clear()


@pytest.mark.parametrize("path", REFUSED_PATHS)
def test_paths_that_leave_the_data_api_are_refused(path: str) -> None:
    with pytest.raises(ValueError, match="dst_path"):
        normalize_data_path(path)


@pytest.mark.parametrize(("path", "normalized"), ACCEPTED_PATHS.items())
def test_paths_under_the_data_api_are_accepted(path: str, normalized: str) -> None:
    assert normalize_data_path(path) == normalized


def test_a_refused_path_is_refused_each_time() -> None:
    for _ in range(2):
        assert normalize_data_path("/users") == "/users"
        with pytest.raises(ValueError, match=r"'/users/\.\.' has a '\.' or '\.\.' segment"):
            normalize_data_path("/users/..")


def _answer(check: Callable[[str], str], path: str) -> str:
    try:
        return check(path)
    except ValueError as refusal:
        return f"refused: {refusal}"


def test_a_path_asked_for_again_gets_the_answer_of_the_check() -> None:
    rng = random.Random(1)  # noqa: S311  # paths to repeat, not a secret
    parts = ["a", "b", "/", ".", "..", "%", "%2e", "%2F", "%25", "?", "#", "\\", "\n", "\x7f", " "]
    paths = ["".join(rng.choices(parts, k=rng.randrange(1, 8))) for _ in range(3000)]
    answers = [_answer(dst_path._normalized, path) for path in paths]

    for _ in range(2):
        assert [_answer(normalize_data_path, path) for path in paths] == answers
    refused = sum(answer.startswith("refused") for answer in answers)
    assert 300 < refused < 2700


def test_few_and_only_short_paths_are_kept() -> None:
    long_path = "/users/" + "a" * 10_000
    for _ in range(2):
        assert normalize_data_path(long_path) == long_path
    assert dst_path._kept.cache_info().currsize == 0

    for number in range(5000):
        normalize_data_path(f"/users/{number}")
    assert dst_path._kept.cache_info().currsize == 1024


def test_a_path_is_checked_once_when_it_is_asked_for_again() -> None:
    path = "/level" * 30
    with counted_work(client_data) as once:
        normalize_data_path(path)
    dst_path._kept.cache_clear()
    with counted_work(client_data) as five_times:
        for _ in range(5):
            normalize_data_path(path)

    assert 0 < five_times.steps < 1.2 * once.steps


def _entry(dst_path: str, url: str) -> DataSourceEntry:
    return DataSourceEntry(url=url, topics=[TOPIC], dst_path=dst_path)


@pytest.mark.asyncio
async def test_a_refused_entry_is_not_fetched_or_stored_and_others_are() -> None:
    dst_path = "/../policies/x"
    updater = _updater({"value": 1})
    store = updater._policy_store
    assert isinstance(store, MockPolicyStoreClient)

    with capture_logs() as logs:
        await _update(
            updater,
            _entry(dst_path, "https://data.example/refused"),
            _entry("/users", "https://data.example/users"),
        )

    handle_url = updater._data_fetcher.handle_url
    assert isinstance(handle_url, AsyncMock)
    fetched_urls = [call.kwargs["url"] for call in handle_url.await_args_list]
    assert fetched_urls == ["https://data.example/users"]
    assert store._data == {"/users": {"value": 1}}
    warnings = [line for line in logs.text if "Refused data entry" in line]
    assert len(warnings) == 1
    assert "WARNING" in warnings[0]
    assert "https://data.example/refused" in warnings[0]
    reports = _entry_reports(updater)
    assert [(r.entry.dst_path, r.fetched, r.saved) for r in reports] == [
        (dst_path, False, False),
        ("/users", True, True),
    ]


@pytest.mark.asyncio
async def test_split_root_data_refuses_keys_that_leave_the_data_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(opal_client_config, "SPLIT_ROOT_DATA", True)
    fetched = {
        "users": [1],
        "..": {"x": 1},
        "a/../../policies": 2,
        "%2e%2e": 3,
        "": {"replaces": "the root"},
    }
    updater = _updater(fetched)
    store = updater._policy_store
    assert isinstance(store, MockPolicyStoreClient)

    with capture_logs() as logs:
        await _update(updater, _entry("/", "https://data.example/all"))

    assert store._data == {"/users": [1]}
    assert len([line for line in logs.text if "Refused data key" in line]) == 4


def test_offline_copy_makes_objects_for_missing_parents() -> None:
    cache = OpaStaticDataCache()

    cache.set("/fresh/3000000", {"a": 1})
    cache.set("/users/123/roles", ["admin"])

    assert cache.get_data() == {
        "fresh": {"3000000": {"a": 1}},
        "users": {"123": {"roles": ["admin"]}},
    }


def test_offline_copy_indexes_existing_lists_only_within_their_length() -> None:
    cache = OpaStaticDataCache()
    cache.set("/arr", [1, 2, 3])

    # as a PUT to OPA does, it inserts the value before the item that is there
    cache.set("/arr/1", 9)
    cache.set("/arr/4", 4)
    with capture_logs() as logs:
        cache.set("/arr/1000000", 5)
        cache.set("/arr/x", 6)
        cache.set("/arr/1000000/deep", 7)

    assert cache.get_data() == {"arr": [1, 9, 2, 3, 4]}
    assert len([line for line in logs.text if "WARNING" in line]) == 3


def test_offline_copy_writes_into_a_list_element() -> None:
    cache = OpaStaticDataCache()
    cache.set("/arr", [{"a": 1}])

    cache.set("/arr/0/b", 2)

    assert cache.get_data() == {"arr": [{"a": 1, "b": 2}]}


def test_offline_copy_reads_a_path_as_opa_does() -> None:
    """OPA percent-decodes each key of a path, and a "*" in one is no wildcard."""
    cache = OpaStaticDataCache()

    cache.set("/a%20b/c%2Fd", {"*": 1, "e": 1})
    cache.patch("/a%20b", [{"op": "add", "path": "/c~1d/100%25", "value": 1}])
    assert cache.get_data() == {"a b": {"c/d": {"*": 1, "e": 1, "100%": 1}}}

    cache.delete("/a%20b/c%2Fd/*")
    cache.delete("/a%20b/missing/e")
    assert cache.get_data() == {"a b": {"c/d": {"e": 1, "100%": 1}}}
