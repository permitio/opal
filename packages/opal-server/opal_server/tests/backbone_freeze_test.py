"""The server's publishes freeze while the broadcaster is in a backbone gap.

``FreezingPubSubEndpoint`` reads the gap from the pub/sub library's broadcaster (``in_gap``,
``gap_count``). A frozen publish reaches no client, during the gap or after it: the resync after
the gap has the worker's clients fetch their policy and data again. The first publish a gap
freezes is a WARNING, the next ones DEBUG, and the first publish after the gap says how many
there were. Each counts ``opal_server.broadcast.frozen_publishes``, tagged with what it carried.
"""

import asyncio
import re
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager

import pytest
from fastapi_websocket_pubsub import ALL_TOPICS, EventBroadcaster, PubSubEndpoint
from fastapi_websocket_pubsub.event_notifier import EventNotifier, Subscription
from opal_common.monitoring import metrics
from opal_common.tests.log_capture import CapturedRecords, capture_records
from opal_server.backbone import (
    FROZEN_PUBLISHES_METRIC,
    FreezingPubSubEndpoint,
    PublishFrozenError,
)
from opal_server.tests.scope_policy_clone_wait_test import until
from opal_server.tests.shared_backbone import CHANNEL, SharedBackbone

FREEZING = "Broadcaster backbone gap; freezing publish"
_GAP_WARNING = re.compile(rf"{FREEZING}|Backbone recovered; froze \d+")


def _recovered(count: int) -> str:
    return f"Backbone recovered; froze {count}"


def _gap_warnings(logs: CapturedRecords) -> list[str]:
    """The warnings about the freeze, in the order they were logged, each cut to its start."""
    return [
        match[0]
        for record in logs.emitted
        if record["level"].name == "WARNING" and (match := _GAP_WARNING.match(record["message"]))
    ]


class _Worker:
    """A worker's endpoint over a broadcaster on its own backbone, and what its clients got."""

    def __init__(self, *, freeze: bool = True, exempt: Sequence[str] = ()) -> None:
        self.backbone = SharedBackbone()
        notifier = EventNotifier()
        self.broadcaster = EventBroadcaster(
            "memory://",
            notifier,
            channel=CHANNEL,
            broadcast_type=self.backbone.factory,
            backoff_min=0.01,
            backoff_max=0.02,
            operation_timeout=1.0,
            settle_seconds=0,
        )
        self.endpoint = FreezingPubSubEndpoint(
            broadcaster=self.broadcaster,
            notifier=notifier,
            freeze_on_disconnect=freeze,
            freeze_exempt_topics=exempt,
        )
        self.delivered: list[object] = []

    async def record(self, _subscription: Subscription, data: object) -> None:
        self.delivered.append(data)

    async def lose_the_backbone(self) -> None:
        self.backbone.fault()
        await until(lambda: self.broadcaster.in_gap)

    async def get_it_back(self) -> None:
        self.backbone.recover()
        await until(lambda: self.broadcaster.is_connected)


@asynccontextmanager
async def _running(worker: _Worker) -> AsyncGenerator[_Worker]:
    await worker.endpoint.notifier.subscribe("clients", [ALL_TOPICS], worker.record)
    async with worker.broadcaster.get_listening_context():
        await until(lambda: worker.broadcaster.is_connected)
        yield worker


@pytest.fixture
def frozen_counts(monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    """The ``kind`` tag of each ``opal_server.broadcast.frozen_publishes`` count sent."""
    kinds: list[str | None] = []

    def increment(metric: str, tags: dict[str, str] | None = None, value: int = 1) -> None:
        if metric == FROZEN_PUBLISHES_METRIC:
            kinds.extend([(tags or {}).get("kind")] * value)

    monkeypatch.setattr(metrics, "increment", increment)
    return kinds


@pytest.mark.asyncio
async def test_would_freeze_only_in_a_gap_with_the_freeze_on_and_a_topic_not_exempt() -> None:
    topics = ["policy_data"]
    async with _running(_Worker(exempt=["webhook"])) as worker:
        endpoint = worker.endpoint
        assert endpoint.would_freeze(topics) is False

        await worker.lose_the_backbone()
        assert endpoint.would_freeze(topics) is True
        assert endpoint.would_freeze("policy_data") is True
        assert endpoint.would_freeze(["tenant-a:data:policy_data"]) is True
        assert endpoint.would_freeze(["__opal_stats_server_keepalive"]) is False
        assert endpoint.would_freeze(["webhook"]) is False
        assert endpoint.would_freeze(["__opal_stats_wakeup", "policy_data"]) is True
        assert endpoint.would_freeze([]) is True
        assert endpoint.would_freeze(None) is True

        await worker.get_it_back()
        assert endpoint.would_freeze(topics) is False


@pytest.mark.asyncio
async def test_nothing_freezes_with_the_freeze_off_or_without_a_broadcaster() -> None:
    async with _running(_Worker(freeze=False)) as worker:
        await worker.lose_the_backbone()
        assert worker.endpoint.would_freeze(["policy_data"]) is False
    single = FreezingPubSubEndpoint(notifier=EventNotifier())
    assert single.would_freeze(["policy_data"]) is False


@pytest.mark.asyncio
async def test_a_worker_whose_first_attempt_failed_freezes() -> None:
    """Its clients would miss the other workers' publishes too: the resync follows the gap."""
    worker = _Worker()
    worker.backbone.fault()
    async with worker.broadcaster.get_listening_context():
        await until(lambda: worker.broadcaster.in_gap)
        assert worker.endpoint.would_freeze(["policy_data"]) is True


@pytest.mark.asyncio
async def test_a_publish_in_a_gap_reaches_no_client_and_the_gap_is_summed_up_after() -> None:
    async with _running(_Worker()) as worker:
        await worker.lose_the_backbone()
        with capture_records() as logs:
            await worker.endpoint.publish(["policy_data"], {"x": 1})
            await worker.endpoint.notify(["policy_data"], {"x": 2})
            assert worker.delivered == []
            assert _gap_warnings(logs) == [FREEZING]
            await worker.get_it_back()
            await worker.endpoint.publish(["policy_data"], {"x": 3})
            await worker.endpoint.publish(["policy_data"], {"x": 4})
    assert worker.delivered == [{"x": 3}, {"x": 4}]
    assert _gap_warnings(logs) == [FREEZING, _recovered(2)]


@pytest.mark.asyncio
async def test_publish_or_raise_says_that_the_gap_froze_the_publish(
    frozen_counts: list[str | None],
) -> None:
    """It is logged and counted as ``publish``'s is; only the caller learns of it too."""
    async with _running(_Worker(exempt=["webhook"])) as worker:
        await worker.endpoint.publish_or_raise(["policy:."], {"x": 1})
        await worker.lose_the_backbone()
        with capture_records() as logs:
            with pytest.raises(PublishFrozenError):
                await worker.endpoint.publish_or_raise(["policy:."], {"x": 2})
            await worker.endpoint.publish_or_raise(["webhook"], {"w": 1})
            await worker.get_it_back()
            await worker.endpoint.publish_or_raise(["policy:."], {"x": 3})
    assert worker.delivered == [{"x": 1}, {"w": 1}, {"x": 3}]
    assert _gap_warnings(logs) == [FREEZING, _recovered(1)]
    assert frozen_counts == ["policy"]


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["publish", "publish_or_raise"])
async def test_no_other_task_runs_between_the_gap_check_and_the_publish(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """A gap could open there, and the publish would go out to this worker's clients alone."""
    order: list[str] = []

    async def publish(_self: PubSubEndpoint, _topics: list[str], _data: object = None) -> None:
        order.append("published")

    monkeypatch.setattr(PubSubEndpoint, "publish", publish)
    endpoint = FreezingPubSubEndpoint(notifier=EventNotifier())
    asyncio.get_running_loop().call_soon(order.append, "another task")

    await getattr(endpoint, method)(["policy:."], {"x": 1})
    await asyncio.sleep(0)

    assert order == ["published", "another task"]


@pytest.mark.asyncio
async def test_an_exempt_publish_in_a_gap_is_delivered_and_the_gap_goes_on() -> None:
    async with _running(_Worker(exempt=["webhook"])) as worker:
        await worker.lose_the_backbone()
        with capture_records() as logs:
            await worker.endpoint.publish(["policy_data"], {"x": 1})
            await worker.endpoint.publish(["webhook"], {"w": 1})
            await worker.endpoint.publish(["__opal_stats_wakeup"], {"s": 1})
            await worker.endpoint.publish(["policy_data"], {"x": 2})
            assert worker.delivered == [{"w": 1}, {"s": 1}]
            assert _gap_warnings(logs) == [FREEZING]
            await worker.get_it_back()
            await worker.endpoint.publish(["policy_data"], {"x": 3})
    assert _gap_warnings(logs) == [FREEZING, _recovered(2)]


@pytest.mark.asyncio
async def test_back_to_back_gaps_are_summed_up_apart() -> None:
    """A gap that opens before any publish after the last one starts its own count."""
    async with _running(_Worker()) as worker:
        await worker.lose_the_backbone()
        with capture_records() as logs:
            await worker.endpoint.publish(["policy_data"], {"x": 1})
            await worker.endpoint.publish(["policy_data"], {"x": 2})
            await worker.get_it_back()
            await worker.lose_the_backbone()
            await worker.endpoint.publish(["policy_data"], {"x": 3})
            assert _gap_warnings(logs) == [FREEZING, _recovered(2), FREEZING]
            await worker.get_it_back()
            await worker.endpoint.publish(["policy_data"], {"x": 4})
    assert worker.delivered == [{"x": 4}]
    assert _gap_warnings(logs) == [FREEZING, _recovered(2), FREEZING, _recovered(1)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("topics", "kind"),
    [
        pytest.param(["policy_data"], "data", id="data-topic"),
        pytest.param(["policy_data", "policy_data/users"], "data", id="data-topics"),
        pytest.param(["tenant-a:data:policy_data"], "data", id="scope-data-topic"),
        pytest.param(["policy:."], "policy", id="policy-topic"),
        pytest.param(["policy:rbac", "policy:abac"], "policy", id="policy-topics"),
        pytest.param(["tenant-a:policy:."], "policy", id="scope-policy-topic"),
        pytest.param(["policy:.", "policy_data"], "other", id="policy-and-data"),
        pytest.param([], "other", id="no-topics"),
    ],
)
async def test_a_frozen_publish_is_counted_by_kind(
    frozen_counts: list[str | None], topics: list[str], kind: str
) -> None:
    async with _running(_Worker()) as worker:
        await worker.lose_the_backbone()
        await worker.endpoint.publish(topics, {"x": 1})
        await worker.endpoint.publish(topics, {"x": 2})
    assert frozen_counts == [kind, kind]


@pytest.mark.asyncio
async def test_a_publish_no_gap_freezes_is_not_counted(frozen_counts: list[str | None]) -> None:
    async with _running(_Worker(exempt=["webhook"])) as worker:
        await worker.endpoint.publish(["policy_data"], {"x": 1})
        await worker.lose_the_backbone()
        await worker.endpoint.publish(["webhook"], {"w": 1})
        await worker.endpoint.publish(["__opal_stats_wakeup"], {"s": 1})
    async with _running(_Worker(freeze=False)) as unfrozen:
        await unfrozen.lose_the_backbone()
        await unfrozen.endpoint.publish(["policy_data"], {"x": 2})
    assert len(worker.delivered) == 3
    assert unfrozen.delivered == [{"x": 2}]
    assert frozen_counts == []
