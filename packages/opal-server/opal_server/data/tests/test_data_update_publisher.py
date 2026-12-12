import json
import os
import secrets
from typing import Dict, List, Optional, Tuple
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi_websocket_pubsub import PubSubEndpoint
from opal_client.data.updater import DataUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common.fetcher.providers.http_fetch_provider import (
    HttpFetcherConfig,
    HttpMethods,
)
from opal_common.schemas.data import DataSourceEntry, DataUpdate
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.topics.publisher import ServerSideTopicPublisher
from opal_server.config import opal_server_config
from opal_server.data.data_update_publisher import (
    DataUpdatePublisher,
    DataUpdateTooLarge,
    TooBigForTheBackbone,
    broadcast_too_big,
    json_size,
    largest_broadcast_bytes,
    refuse_oversized_data_update,
)
from opal_server.pubsub_resilience import POSTGRES_NOTIFY_MAX_BYTES


def test_topic_combos():
    get_topic_combos = DataUpdatePublisher.get_topic_combos

    assert set(get_topic_combos("a/b/c")) == {"a", "a/b", "a/b/c"}
    assert set(get_topic_combos("x:a/b/c")) == {"x:a", "x:a/b", "x:a/b/c"}
    assert set(get_topic_combos("x:y:a/b/c")) == {"x:y:a", "x:y:a/b", "x:y:a/b/c"}


class _RecordingPublisher:
    def __init__(self):
        self.published = []

    async def publish(self, topics, data=None):
        self.published.append((topics, data))


@pytest.mark.asyncio
async def test_published_payload_is_json_serializable():
    """The published payload must contain only plain JSON types.

    A python-mode ``model_dump()`` keeps enum members (``HttpMethods.GET``
    inside a fetcher config), which v1's ``.dict()`` unwrapped at dump time but
    v2 does not - leaving a payload any downstream ``json.dumps`` rejects.
    """
    publisher = _RecordingPublisher()
    update = DataUpdate(
        reason="test",
        entries=[
            DataSourceEntry(
                url="http://example.com/data",
                topics=["policy_data"],
                config=HttpFetcherConfig(
                    headers={"Authorization": "Bearer x"}, method=HttpMethods.POST
                ),
            )
        ],
    )

    await DataUpdatePublisher(publisher).publish_data_updates(update)

    assert publisher.published, "nothing was published"
    for _topics, payload in publisher.published:
        # raises TypeError on an enum member surviving the dump
        json.dumps(payload)


@pytest.mark.asyncio
async def test_publish_data_updates_line_is_debug_and_missing_topics_warning_stays():
    """The per-update line is DEBUG (at INFO it was one indexed line per data
    update); the missing-topics warning stays visible at the deployed level.

    Both lines redact the entries' credentials.
    """
    update = DataUpdate(
        reason="test reason",
        entries=[
            DataSourceEntry(url="http://example.com/a", topics=["a/b"]),
            DataSourceEntry(
                url="https://user:s3cret@example.com/b?token=FAKE-TOKEN", topics=[]
            ),
        ],
    )

    publisher = _RecordingPublisher()
    with capture_records() as logs:
        await DataUpdatePublisher(publisher).publish_data_updates(update)

    # The update is still published, with every topic combination.
    [(topics, data)] = publisher.published
    assert set(topics) == {"a", "a/b"}
    assert data["reason"] == "test reason"

    pid = os.getpid()
    [line] = starting_with(logs.emitted, f"[{pid}] Publishing data update to topics:")
    assert line["level"].name == "DEBUG"
    assert line["extra"]["topics"] == {"a", "a/b"}
    assert line["extra"]["reason"] == "test reason"
    # Logged entries keep the topics as given, from before the expansion.
    assert [e["topics"] for e in line["extra"]["entries"]] == [["a/b"], []]
    # Shown at DEBUG, the entries' URLs are redacted at the call site.
    logged_urls = [e["url"] for e in line["extra"]["entries"]]
    assert logged_urls[0] == "http://example.com/a"
    assert "example.com/b" in logged_urls[1]
    assert "s3cret" not in logged_urls[1]
    assert "FAKE-TOKEN" not in logged_urls[1]

    [warning] = starting_with(logs.emitted, f"[{pid}] No topics were provided")
    assert warning["level"].name == "WARNING"
    assert "s3cret" not in warning["message"]
    assert "FAKE-TOKEN" not in warning["message"]

    assert starting_with(logs.deployed, f"[{pid}] No topics were provided")
    assert not starting_with(logs.deployed, f"[{pid}] Publishing data update")


# --- what a client on several topics of one update gets --------------------------

USERS_URL = "https://data.example/users"
GROUPS_URL = "https://data.example/groups"


class _Client:
    """An opal-client data updater subscribed to ``topics`` on an in-process
    pub/sub endpoint: what it is delivered, what it fetches, and the reports
    it sends."""

    def __init__(self, topics: List[str]):
        self.topics = topics
        self.deliveries: List[str] = []
        fetcher = MagicMock()
        fetcher.handle_url = AsyncMock(return_value={"value": 1})
        self._updater = DataUpdater(
            token="client-token",
            pubsub_url="ws://localhost:1/ws",
            data_sources_config_url="http://localhost:1/data/config",
            policy_store=MockPolicyStoreClient(),
            data_fetcher=fetcher,
            data_topics=topics,
            should_send_reports=False,
        )
        self._updater._send_reports = AsyncMock()

    async def subscribe(self, endpoint: PubSubEndpoint) -> None:
        await endpoint.subscribe(self.topics, self._deliver)

    async def _deliver(self, subscription, data) -> None:
        self.deliveries.append(subscription.topic)
        await self._updater._update_policy_data(DataUpdate.model_validate(data))

    @property
    def fetched(self) -> List[str]:
        calls = self._updater._data_fetcher.handle_url.await_args_list
        return sorted(call.kwargs["url"] for call in calls)

    @property
    def reports(self) -> List[List[str]]:
        """The URLs of the entries each report covers."""
        calls = self._updater._send_reports.await_args_list
        return sorted(
            sorted(report.entry.url for report in call.args[0]) for call in calls
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "client_topics, reports",
    [
        (["policy_data/users", "policy_data/groups"], [[GROUPS_URL], [USERS_URL]]),
        (["policy_data"], [[GROUPS_URL, USERS_URL]]),
    ],
    ids=["on both entries' topics", "on their parent topic"],
)
async def test_a_client_gets_one_delivery_and_one_report_per_topic_it_is_on(
    client_topics, reports
):
    """A client gets an update once for each of its topics the update is
    published on, and sends a report for each delivery. Each delivery holds
    only the entries on its topic, so the client fetches, and reports, each
    entry once: a client on both entries' topics used to get both entries
    in each delivery, and fetched and reported each twice."""
    endpoint = PubSubEndpoint()
    client = _Client(client_topics)
    await client.subscribe(endpoint)
    update = DataUpdate(
        reason="users and groups",
        entries=[
            DataSourceEntry(url=USERS_URL, topics=["policy_data/users"]),
            DataSourceEntry(url=GROUPS_URL, topics=["policy_data/groups"]),
        ],
    )

    async with ServerSideTopicPublisher(endpoint) as publisher:
        await DataUpdatePublisher(publisher).publish_data_updates(update)

    assert sorted(client.deliveries) == sorted(client_topics)
    assert client.reports == reports
    assert client.fetched == [GROUPS_URL, USERS_URL]


# --- each topic is sent only its own entries -------------------------------------

POSTGRES = "postgres://opal:secret@db:5432/opal"


def _keyed_entry(url: str, topics: List[str]) -> Tuple[DataSourceEntry, str]:
    """An entry on ``topics`` whose fetch sends an Authorization header made
    for this run, and the header's value."""
    key = f"Bearer {secrets.token_urlsafe(24)}"
    entry = DataSourceEntry(
        url=url, topics=topics, config={"headers": {"Authorization": key}}
    )
    return entry, key


def _inline_entry(topic: str, pad: int) -> DataSourceEntry:
    return DataSourceEntry(
        url="", topics=[topic], dst_path=f"/{topic}", data={"pad": "x" * pad}
    )


async def _publish(update: DataUpdate) -> _RecordingPublisher:
    publisher = _RecordingPublisher()
    await DataUpdatePublisher(publisher).publish_data_updates(update)
    return publisher


def _sent_by_topic(publisher: _RecordingPublisher) -> Dict[str, List[dict]]:
    """Every payload published on each topic."""
    sent: Dict[str, List[dict]] = {}
    for topics, payload in publisher.published:
        for topic in topics:
            sent.setdefault(topic, []).append(payload)
    return sent


def _urls(payload: dict) -> List[str]:
    return [entry["url"] for entry in payload["entries"]]


@pytest.mark.asyncio
async def test_each_topic_is_sent_only_its_own_entries():
    entry_a, key_a = _keyed_entry("https://data.example/a", ["scopeA:data:x"])
    entry_b, key_b = _keyed_entry("https://data.example/b", ["scopeB:data:y"])
    update = DataUpdate(
        id="update-1",
        reason="two scopes",
        entries=[entry_a, entry_b],
        callback={"callbacks": ["https://callbacks.example/done"]},
    )

    sent = _sent_by_topic(await _publish(update))

    assert sorted(sent) == ["scopeA:data:x", "scopeB:data:y"]
    [on_a] = sent["scopeA:data:x"]
    [on_b] = sent["scopeB:data:y"]
    assert key_a in json.dumps(on_a)
    assert key_b not in json.dumps(on_a)
    assert key_b in json.dumps(on_b)
    assert key_a not in json.dumps(on_b)
    for payload in (on_a, on_b):
        assert payload["id"] == "update-1"
        assert payload["reason"] == "two scopes"
        assert payload["callback"] == {"callbacks": ["https://callbacks.example/done"]}


@pytest.mark.asyncio
async def test_an_entry_on_both_topics_reaches_both():
    shared, shared_key = _keyed_entry("https://data.example/shared", ["x", "y"])
    only_x, only_x_key = _keyed_entry("https://data.example/only-x", ["x"])

    sent = _sent_by_topic(await _publish(DataUpdate(entries=[only_x, shared])))

    [on_x] = sent["x"]
    [on_y] = sent["y"]
    assert _urls(on_x) == ["https://data.example/only-x", "https://data.example/shared"]
    assert _urls(on_y) == ["https://data.example/shared"]
    assert shared_key in json.dumps(on_y)
    assert only_x_key not in json.dumps(on_y)


@pytest.mark.asyncio
async def test_topics_sent_the_same_entries_share_one_publish():
    """An update whose entries are all on the same topics is one publish on
    all of them, as before; an entry without topics goes to no topic."""
    first, _ = _keyed_entry("https://data.example/1", ["x", "y"])
    second, _ = _keyed_entry("https://data.example/2", ["y", "x"])
    no_topics, no_topics_key = _keyed_entry("https://data.example/none", [])

    publisher = await _publish(DataUpdate(entries=[first, no_topics, second]))

    [(topics, payload)] = publisher.published
    assert sorted(topics) == ["x", "y"]
    assert _urls(payload) == ["https://data.example/1", "https://data.example/2"]
    assert no_topics_key not in json.dumps(payload)


@pytest.mark.asyncio
async def test_an_entry_on_a_topic_and_its_parent_is_sent_once():
    entry, _ = _keyed_entry(USERS_URL, ["policy_data/users", "policy_data"])

    publisher = await _publish(DataUpdate(entries=[entry]))

    [(topics, payload)] = publisher.published
    assert sorted(topics) == ["policy_data", "policy_data/users"]
    assert _urls(payload) == [USERS_URL]


@pytest.mark.asyncio
async def test_a_single_topic_update_is_one_publish_with_its_whole_payload():
    update = DataUpdate(
        id="update-2",
        reason="users",
        entries=[
            DataSourceEntry(url=USERS_URL, topics=["policy_data/users"]),
            _inline_entry("policy_data/users", 10),
        ],
        callback={"callbacks": ["https://callbacks.example/done"]},
    )
    expected = update.model_copy(deep=True)
    for entry in expected.entries:
        entry.topics = ["policy_data", "policy_data/users"]

    publisher = await _publish(update)

    [(topics, payload)] = publisher.published
    assert sorted(topics) == ["policy_data", "policy_data/users"]
    assert payload == expected.model_dump(by_alias=True, mode="json")


@pytest.fixture
def limits(monkeypatch):
    """Set OPAL_DATA_UPDATE_MAX_BYTES and the broadcaster backbone."""

    def set_limits(max_bytes: int, broadcast_uri: Optional[str] = None) -> None:
        monkeypatch.setattr(opal_server_config, "DATA_UPDATE_MAX_BYTES", max_bytes)
        monkeypatch.setattr(opal_server_config, "BROADCAST_URI", broadcast_uri)

    return set_limits


@pytest.mark.asyncio
@pytest.mark.parametrize("big_first", [True, False], ids=["big first", "big last"])
@pytest.mark.parametrize(
    "max_bytes, broadcast_uri, pad, refused",
    [
        (2000, None, 5000, DataUpdateTooLarge),
        (0, POSTGRES, POSTGRES_NOTIFY_MAX_BYTES + 1000, TooBigForTheBackbone),
    ],
    ids=["OPAL_DATA_UPDATE_MAX_BYTES", "Postgres NOTIFY"],
)
async def test_an_update_whose_part_is_too_big_publishes_nothing(
    limits, max_bytes, broadcast_uri, pad, refused, big_first
):
    limits(max_bytes, broadcast_uri)
    entries = [_inline_entry("small", 10), _inline_entry("big", pad)]
    if big_first:
        entries.reverse()
    update = DataUpdate(entries=entries)

    publisher = _RecordingPublisher()
    with pytest.raises(refused):
        await DataUpdatePublisher(publisher).publish_data_updates(update)

    assert publisher.published == []


@pytest.mark.asyncio
async def test_parts_within_the_size_limit_are_published_though_the_whole_is_not(
    limits,
):
    """The limit holds each topic's part, the message its subscribers get."""
    limits(5000)
    update = DataUpdate(entries=[_inline_entry("x", 3000), _inline_entry("y", 3000)])
    assert json_size(update.model_dump(by_alias=True, mode="json")) > 5000

    refuse_oversized_data_update(update)
    publisher = await _publish(update)

    assert sorted(_sent_by_topic(publisher)) == ["x", "y"]


@pytest.mark.asyncio
async def test_parts_that_fit_notify_are_published_though_the_whole_does_not(limits):
    """On a Postgres backbone each topic's broadcast carries its own part."""
    limits(0, POSTGRES)
    update = DataUpdate(entries=[_inline_entry("x", 5000), _inline_entry("y", 5000)])

    assert broadcast_too_big(update) == 0
    assert largest_broadcast_bytes(update) < POSTGRES_NOTIFY_MAX_BYTES
    publisher = await _publish(update)

    assert sorted(_sent_by_topic(publisher)) == ["x", "y"]


def test_the_checks_before_publishing_measure_the_too_big_part(limits):
    """``refuse_oversized_data_update`` and ``broadcast_too_big``, which
    ``PUT /scopes`` runs before it stores a scope, refuse what
    ``publish_data_updates`` would."""
    limits(2000, POSTGRES)
    update = DataUpdate(
        entries=[_inline_entry("small", 10), _inline_entry("big", 9000)]
    )

    with pytest.raises(DataUpdateTooLarge):
        refuse_oversized_data_update(update)
    assert broadcast_too_big(update) >= POSTGRES_NOTIFY_MAX_BYTES
    assert update.entries[1].topics == ["big"]
