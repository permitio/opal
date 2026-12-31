"""A source that answers late, or not at all, with OPAL_HTTP_FETCHER_SECOND_REQUEST_AFTER set.

One that begins each answer late, or pauses in the middle of it, is loaded when it would have been
without the setting, by the first request, also when it refuses the others. One that never answers
some requests is loaded by the first one that it does answer. A source that is silent keeps none
of the workers from the others but the one that it has without the setting. The receiver of a
report gets it once, however slow it is.

The source, or the receiver, answers when the test says so, on a clock that the test moves.
"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import pytest
from opal_client.callbacks.register import CallbacksRegister
from opal_client.callbacks.reporter import CallbacksReporter
from opal_client.config import opal_client_config
from opal_client.data.updater import DataUpdater
from opal_client.policy.options import ConnRetryOptions
from opal_client.tests.data_entry_keeps_retrying_test import (
    TOPIC,
    _entry,
    _retry_after,
    _Store,
    _until,
)
from opal_common.config import opal_common_config
from opal_common.fetcher.providers.http_fetch_provider import HttpFetcherConfig
from opal_common.fetcher.tests.http_fetch_pausing_answer_test import Received
from opal_common.fetcher.tests.http_fetch_second_request_test import (
    BODY,
    DATA,
    Source,
    _first_goes_on_alone,
)
from opal_common.schemas.data import DataUpdate, DataUpdateReport
from opal_common.tests.loop_clock import LoopClock
from opal_common.tests.redaction_fixtures import capture_logs

# As 5, 60 and 60 seconds, an answer that begins after 30, and a source that takes requests without
# an answer for 8. They are a thousand times as long, so that they end only when the test moves the
# clock.
AFTER = 5_000
REQUEST_LIMIT = FETCH_LIMIT = 60_000
SLOW_ANSWER = 30_000
SWALLOWS = 8_000


@pytest.fixture(autouse=True, params=["aiohttp", "httpx"])
def _limits(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", request.param)
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_SECOND_REQUEST_AFTER", AFTER)
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_TIMEOUT", REQUEST_LIMIT)
    monkeypatch.setattr(opal_common_config, "FETCHING_CALLBACK_TIMEOUT", FETCH_LIMIT)
    monkeypatch.setattr(opal_common_config, "DATA_UPDATE_ALLOW_LOCAL_ADDRESSES", True)
    monkeypatch.setattr(
        opal_client_config, "DATA_UPDATER_CONN_RETRY", ConnRetryOptions(attempts=14, wait_time=0)
    )
    _retry_after(monkeypatch, 0)


@asynccontextmanager
async def _updated(source: Source, store: _Store) -> AsyncGenerator[DataUpdater]:
    """A data updater that has been told to load ``source`` into ``store``."""
    updater = DataUpdater(
        token="client-token",
        pubsub_url="ws://127.0.0.1:1/ws",
        data_sources_config_url="http://127.0.0.1:1/data/config",
        policy_store=store,
        data_topics=[TOPIC],
        should_send_reports=False,
    )
    await updater._data_fetcher.start()
    await updater._retry_fetcher.start()
    try:
        await updater.trigger_data_update(DataUpdate(entries=[_entry(source.url(), "/users")]))
        yield updater
    finally:
        await updater.stop()


@pytest.mark.asyncio
async def test_a_source_that_always_answers_late_is_loaded_by_its_first_request() -> None:
    source, store = Source(), _Store()
    async with source.serving(), _updated(source, store):
        clock = LoopClock()
        first = await source.next_request()
        others = []
        # at 5, 10 and 20 seconds
        for wait in (AFTER, AFTER, 2 * AFTER):
            clock.advance(wait)
            others.append(await source.next_request())
        clock.advance(SLOW_ANSWER - 4 * AFTER)
        assert await source.asked_no_more()
        first.answer()
        await _until(lambda: store.document == {"users": DATA})
        for request in others:
            await request.end()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["429 Too Many Requests", "503 Service Unavailable"])
async def test_a_late_source_that_refuses_a_request_beside_another_is_loaded_too(
    status: str,
) -> None:
    source, store = Source(), _Store()
    async with source.serving(), _updated(source, store):
        clock = LoopClock()
        first = await source.next_request()
        for wait in (AFTER, AFTER, 2 * AFTER):
            clock.advance(wait)
            (await source.next_request()).answer(status)
            await _first_goes_on_alone()
        clock.advance(SLOW_ANSWER - 4 * AFTER)
        assert await source.asked_no_more()
        assert not first.closed.is_set()
        first.answer()
        await _until(lambda: store.document == {"users": DATA})


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["401 Unauthorized", "403 Forbidden"])
async def test_when_the_first_request_stays_silent_and_all_others_are_refused_it_is_fetched_later(
    monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    """As after a timeout: the first request alone decides, and to it a refusal would be final."""
    monkeypatch.setattr(
        opal_client_config, "DATA_UPDATER_CONN_RETRY", ConnRetryOptions(attempts=1, wait_time=0)
    )
    monkeypatch.setattr(opal_common_config, "FETCHING_CALLBACK_TIMEOUT", 10 * REQUEST_LIMIT)
    source, store = Source(), _Store()
    async with source.serving(), _updated(source, store):
        clock = LoopClock()
        first = await source.next_request()
        for wait in (AFTER, AFTER, 2 * AFTER, 4 * AFTER):
            clock.advance(wait)
            (await source.next_request()).answer(status)
            await _first_goes_on_alone()
        clock.advance(REQUEST_LIMIT)
        await first.end()
        (await source.next_request()).answer()
        await _until(lambda: store.document == {"users": DATA})


@pytest.mark.asyncio
async def test_a_source_that_swallows_requests_for_a_while_is_loaded_by_the_next_one() -> None:
    source, store = Source(), _Store()
    async with source.serving(), _updated(source, store):
        clock = LoopClock()
        swallowed = [await source.next_request()]
        clock.advance(AFTER)
        swallowed.append(await source.next_request())
        clock.advance(SWALLOWS - AFTER)
        # from here on it answers, but only new requests
        assert await source.asked_no_more()
        assert store.document == {}
        clock.advance(2 * AFTER - SWALLOWS)
        (await source.next_request()).answer()
        await _until(lambda: store.document == {"users": DATA})
        for request in swallowed:
            await request.end()


@pytest.mark.asyncio
async def test_after_an_answer_that_stops_the_data_is_loaded_by_the_next_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received = Received(monkeypatch)
    source, store = Source(), _Store()
    async with source.serving(), _updated(source, store):
        clock = LoopClock()
        stopped = await source.next_request()
        await received.send(stopped, BODY[:1], begins=BODY)
        clock.advance(AFTER)
        (await source.next_request()).answer()
        await _until(lambda: store.document == {"users": DATA})
        await stopped.end()


@pytest.mark.asyncio
async def test_a_source_that_pauses_in_each_answer_is_loaded_by_its_first_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received = Received(monkeypatch)
    source, store = Source(), _Store()
    async with source.serving(), _updated(source, store):
        clock = LoopClock()
        requests = [await source.next_request()]
        for wait in (AFTER, AFTER, 2 * AFTER):
            await received.send(requests[-1], BODY[:1], begins=BODY)
            clock.advance(wait)
            requests.append(await source.next_request())
        clock.advance(SLOW_ANSWER - 4 * AFTER)
        assert await source.asked_no_more()
        assert store.document == {}
        requests[0].send(BODY[1:])
        await _until(lambda: store.document == {"users": DATA})
        for request in requests[1:]:
            await request.end()


@pytest.mark.asyncio
async def test_second_requests_take_no_worker_from_another_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Five silent sources and six workers: the sixth fetches the change of one that answers."""
    monkeypatch.setattr(opal_common_config, "FETCHING_WORKER_COUNT", 6)
    silent, healthy, store = Source(), Source(), _Store()
    async with silent.serving(), healthy.serving(), _updated(silent, store) as updater:
        clock = LoopClock()
        for number in range(1, 5):
            entry = _entry(silent.url(f"/{number}"), f"/silent/{number}")
            await updater.trigger_data_update(DataUpdate(entries=[entry]))
        for _ in range(5):
            await silent.next_request()
        clock.advance(AFTER)
        for _ in range(5):
            await silent.next_request()

        update = DataUpdate(entries=[_entry(healthy.url(), "/healthy")])
        await updater.trigger_data_update(update)
        (await healthy.next_request()).answer()
        await _until(lambda: store.document == {"healthy": DATA})
        assert await silent.asked_no_more()


@pytest.mark.asyncio
async def test_a_report_to_a_slow_receiver_is_sent_once_and_confirmed() -> None:
    receiver, register = Source(), CallbacksRegister()
    async with receiver.serving():
        register.put(receiver.url("/report"), config=HttpFetcherConfig(method="post"))
        reporter = CallbacksReporter(register)
        await reporter.start()
        clock = LoopClock()
        try:
            with capture_logs() as logs:
                report = DataUpdateReport(update_id="update-1", reports=[])
                sending = asyncio.create_task(reporter.report_update_results(report))
                request = await receiver.next_request()
                clock.advance(SLOW_ANSWER)
                assert await receiver.asked_no_more()
                assert not request.closed.is_set()
                request.answer()
                await _until(sending.done)
        finally:
            await reporter.stop()

    assert b"update-1" in request.body
    assert [line for line in logs.text if "Failed to send report" in line] == []
