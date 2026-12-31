"""A fetch that follows an outdated answer asks the source for a new one.

While an entry was fetched, an older entry of the same data was written, and the answer may be
from before that. The client fetches the entry again. A source that keeps its answers would give
the same one again, which then went over the newer data. So that fetch, and each later one of the
entry, sends ``Cache-Control: no-cache``.

No other fetch does. A source gives many clients one kept answer, and most of all when it is in
trouble it should not have to make one for each.
"""

import asyncio
from collections.abc import AsyncIterator
from typing import Any, override
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from multidict import CIMultiDictProxy
from opal_client.config import opal_client_config
from opal_client.data import updater
from opal_client.data.fetcher import DataFetcher
from opal_client.policy.options import ConnRetryOptions
from opal_client.tests.data_entry_keeps_retrying_test import (
    ALICE,
    STUCK,
    USERS,
    _entry,
    _put,
    _retry_after,
    _saved,
    _until,
)
from opal_client.tests.data_updater_slow_fetch_test import (
    BOB,
    PATIENCE,
    _assert_each_saved_once,
    _Fetch,
    _HeldClient,
    _HeldSources,
    _versions,
    _World,
)
from opal_common.config import opal_common_config
from opal_common.fetcher.conditional import CacheValidators, NotModified, ValidatedData
from opal_common.fetcher.events import FetcherConfig
from opal_common.schemas.data import DataSourceEntry, JsonableValue
from opal_common.tests.loop_clock import LoopClock, loop_turns

ASKS_ANEW = {"Cache-Control": "no-cache"}
CONDITIONAL = {"conditional_requests": True}
# what every entry here writes, whatever its url
PATH = "/users/alice"


class _NotingSources(_HeldSources):
    """Notes the config of each fetch. Each waits for the test, so ``documents`` stays empty."""

    def __init__(self) -> None:
        super().__init__()
        self.configs: list[dict[str, Any] | None] = []

    @override
    async def handle_url(
        self,
        url: str | None,
        config: FetcherConfig | dict[str, Any] | None = None,
        data: JsonableValue | None = None,
        *,
        validators: CacheValidators | None = None,
    ) -> JsonableValue:
        if data is None:
            assert not isinstance(config, FetcherConfig)
            self.configs.append(config)
        return await super().handle_url(url, config, data, validators=validators)


class _NotingClient(_HeldClient):
    """A data updater whose fetches the test answers, once it looked at their configs."""

    def __init__(self) -> None:
        self._noted = _NotingSources()
        super(_HeldClient, self).__init__(self._noted)

    def config(self, fetch: _Fetch) -> dict[str, Any]:
        return self._noted.configs[self.sources.fetches.index(fetch)] or {}

    def headers(self, fetch: _Fetch) -> dict[str, str]:
        headers = self.config(fetch).get("headers", {})
        return {str(name): str(value) for name, value in headers.items()}

    async def begin_slow(self, url: str, clock: LoopClock) -> _Fetch:
        """The fetch of an update, which later updates pass."""
        await self.send(_entry(url, PATH))
        fetch = await self.sources.begun(url)
        clock.advance(PATIENCE)
        return fetch

    async def save_before_newer(
        self, fetch: _Fetch, data: JsonableValue | ValidatedData, clock: LoopClock
    ) -> None:
        """Answers a slow fetch. Its data is written while the newer entries are fetched."""
        writes = len(self.store.history)
        fetch.answer(data)
        await loop_turns()
        clock.advance(2 * PATIENCE)
        await _until(lambda: len(self.store.history) > writes)

    async def outdate(self, entry: DataSourceEntry, clock: LoopClock) -> tuple[_Fetch, _Fetch]:
        """The first fetch of an entry, whose answer is outdated, and the one that follows."""
        slow = await self.begin_slow(BOB, clock)
        await self.send(entry)
        first = await self.sources.begun(entry.url)
        await self.save_before_newer(slow, {"version": 2}, clock)
        first.answer({"version": 1})
        return first, await self.sources.begun(entry.url)


@pytest_asyncio.fixture
async def client() -> AsyncIterator[_NotingClient]:
    stand_in = _NotingClient()
    try:
        yield stand_in
    finally:
        # so that the updates that still wait for their turn end before the stop cancels them
        stand_in.sources.are_down = True
        for fetch in stand_in.sources.under_way():
            fetch.fail()
        async with asyncio.timeout(STUCK):
            await stand_in.updater.stop()


@pytest_asyncio.fixture
async def clock() -> LoopClock:
    return LoopClock()


@pytest.fixture(autouse=True)
def patience(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(updater, "_SLOW_FETCH_SECONDS", PATIENCE)


def _with_config(entry: DataSourceEntry, config: dict[str, Any]) -> DataSourceEntry:
    return entry.model_copy(update={"config": config})


@pytest.mark.asyncio
async def test_a_source_that_keeps_its_answers_brings_no_older_value_back(
    client: _NotingClient, clock: LoopClock
) -> None:
    """It made its answer to the second update before the change, and to the first one after it."""
    slow = await client.begin_slow(BOB, clock)
    second = await client.send(_entry(ALICE, PATH))
    fetch = await client.sources.begun(ALICE)
    kept, has_now = {"version": 2}, {"version": 3}
    await client.save_before_newer(slow, has_now, clock)

    fetch.answer(kept)
    again = await client.sources.begun(ALICE)
    again.answer(has_now if client.headers(again) == ASKS_ANEW else kept)

    assert _saved(await client.first_report(second)) == [True]
    assert _versions(client.store.history) == [3, 3]


@pytest.mark.asyncio
async def test_each_fetch_of_an_entry_after_an_outdated_answer_asks_for_a_new_one(
    client: _NotingClient, clock: LoopClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two older updates are saved while it is fetched. The third fetch fails, and is tried again.

    The next update of the very entry is fetched as usual.
    """
    _retry_after(monkeypatch, 0.002)
    entry = _entry(ALICE, PATH)
    oldest, older = [await client.begin_slow(url, clock) for url in (BOB, USERS)]
    await client.send(entry)
    fetches = [await client.sources.begun(ALICE)]
    for slow in (oldest, older):
        await client.save_before_newer(slow, {"version": 2}, clock)
        fetches[-1].answer({"version": 1})
        fetches.append(await client.sources.begun(ALICE))
    fetches[-1].fail()
    fetches.append(await client.sources.begun(ALICE))
    fetches[-1].answer({"version": 3})
    await _until(client.has_no_retry_left)
    await client.send(entry)
    fetches.append(await client.sources.begun(ALICE))

    sent = [client.headers(fetch) for fetch in fetches]
    assert sent == [{}, ASKS_ANEW, ASKS_ANEW, ASKS_ANEW, {}]
    assert _versions(client.store.history) == [2, 2, 3]


@pytest.mark.asyncio
async def test_an_entry_whose_answer_was_never_outdated_never_asks_for_a_new_one(
    client: _NotingClient, clock: LoopClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its first fetch times out, the second attempt of it fails, and so does the first late retry.

    The source gets each request over HTTP, as the attempts of one fetch are made below the updater.
    """
    _retry_after(monkeypatch, 0.002)
    http_timeout = 3600.0
    monkeypatch.setattr(opal_common_config, "DATA_UPDATE_ALLOW_LOCAL_ADDRESSES", True)
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_TIMEOUT", http_timeout)
    monkeypatch.setattr(opal_common_config, "FETCHING_CALLBACK_TIMEOUT", 10 * http_timeout)
    two_attempts = ConnRetryOptions(attempts=2, wait_time=0)
    monkeypatch.setattr(opal_client_config, "DATA_UPDATER_CONN_RETRY", two_attempts)
    for name, one_attempt in (("_data_fetcher", False), ("_retry_fetcher", True)):
        fetcher = DataFetcher(one_attempt=one_attempt)
        await fetcher.start()
        # the stop of the updater stops it
        monkeypatch.setattr(client.updater, name, fetcher)
    received: list[str | None] = []
    first_came, test_is_over = asyncio.Event(), asyncio.Event()

    async def answer(request: web.Request) -> web.Response:
        received.append(request.headers.get("Cache-Control"))
        if len(received) == 1:
            first_came.set()
            await test_is_over.wait()
        if len(received) < 4:
            return web.Response(status=500)
        return web.json_response({"version": 1})

    app = web.Application()
    app.router.add_get("/", answer)
    async with TestServer(app) as server:
        update = await client.send(_entry(str(server.make_url("/")), PATH))
        async with asyncio.timeout(STUCK):
            await first_came.wait()
        clock.advance(http_timeout + 1)
        assert _saved(await client.first_report(update)) == [False]
        await _until(client.has_no_retry_left)
        test_is_over.set()

    assert received == [None] * 4
    assert _versions(client.store.history) == [1]


@pytest.mark.asyncio
async def test_a_fetch_that_follows_a_not_modified_answer_does_not_ask_for_a_new_one(
    client: _NotingClient, clock: LoopClock
) -> None:
    """The store may no longer have what was not modified: that says nothing of the answer."""
    client.store.get_instance_id = AsyncMock(return_value="opa-1")
    entry = _with_config(_entry(ALICE, PATH), CONDITIONAL)
    validators = CacheValidators(etag='"v1"')
    first = await client.send(entry)
    (await client.sources.begun(ALICE)).answer(
        ValidatedData(data={"version": 1}, validators=validators)
    )
    await client.first_report(first)
    await client.send(entry)
    not_modified = await client.sources.begun(ALICE)
    clock.advance(PATIENCE)
    await client.update(_put(f"{PATH}/role", {"name": "admin"}))

    not_modified.answer(NotModified(validators=validators))
    in_full = await client.sources.begun(ALICE)

    assert client.config(in_full) == CONDITIONAL


@pytest.mark.asyncio
async def test_a_late_entry_that_is_fetched_again_at_once_asks_for_a_new_answer(
    client: _NotingClient, clock: LoopClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The header goes along with those of the entry."""
    _retry_after(monkeypatch, 0.002)
    headers = {"Authorization": "Bearer token"}
    config = {"fetcher": "HttpFetchProvider", "headers": headers}
    slow = await client.begin_slow(BOB, clock)
    await client.send(_with_config(_entry(ALICE, PATH), config))
    (await client.sources.begun(ALICE)).fail()
    retry = await client.sources.begun(ALICE)
    _retry_after(monkeypatch, 3600)
    await client.save_before_newer(slow, {"version": 2}, clock)

    retry.answer({"version": 1})
    again = await client.sources.begun(ALICE)

    assert client.config(retry) == config
    assert client.config(again) == {**config, "headers": {**headers, **ASKS_ANEW}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "config",
    [
        {"headers": {"Cache-control": "max-age=0"}},
        {"fetcher": "OtherFetchProvider", "headers": {"Authorization": "Bearer token"}},
    ],
    ids=["its own Cache-Control", "another fetch provider"],
)
async def test_a_config_that_is_not_to_be_changed_stays_as_it_is(
    client: _NotingClient, clock: LoopClock, config: dict[str, Any]
) -> None:
    first, again = await client.outdate(_with_config(_entry(ALICE, PATH), config), clock)

    assert client.config(first) == config
    assert client.config(again) == config


async def _ask_source(
    config: dict[str, Any], validators: CacheValidators | None
) -> tuple[CIMultiDictProxy[str], Any]:
    """The headers that a source gets for a fetch, and what its 304 comes to."""
    received: list[CIMultiDictProxy[str]] = []

    async def not_modified(request: web.Request) -> web.Response:
        received.append(request.headers)
        return web.Response(status=304)

    app = web.Application()
    app.router.add_get("/", not_modified)
    async with TestServer(app) as server, DataFetcher() as fetcher:
        url = str(server.make_url("/"))
        answer = await fetcher.handle_url(url, config, None, validators=validators)
    [headers] = received
    return headers, answer


@pytest.mark.asyncio
@pytest.mark.parametrize("http_client", ["aiohttp", "httpx"])
async def test_a_conditional_fetch_asks_for_a_new_answer_too(
    client: _NotingClient, clock: LoopClock, monkeypatch: pytest.MonkeyPatch, http_client: str
) -> None:
    """A 304 then says that what was saved meanwhile is what the source has now."""
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", http_client)
    # the server answers at once: only a machine that stands still could make these run out
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_TIMEOUT", 3600.0)
    monkeypatch.setattr(opal_common_config, "FETCHING_CALLBACK_TIMEOUT", 3600)
    client.store.get_instance_id = AsyncMock(return_value="opa-1")
    entry = _with_config(_entry(ALICE, PATH), CONDITIONAL)
    old, new = (
        ValidatedData(data={"version": version}, validators=CacheValidators(etag=f'"v{version}"'))
        for version in (1, 2)
    )
    await client.send(entry)
    slow = await client.sources.begun(ALICE)
    clock.advance(PATIENCE)
    second = await client.send(entry)
    fetch = await client.sources.begun(ALICE)
    await client.save_before_newer(slow, new, clock)

    fetch.answer(old)
    again = await client.sources.begun(ALICE)
    headers, answer = await _ask_source(client.config(again), again.validators)
    again.answer(answer)

    assert (headers["Cache-Control"], headers["If-None-Match"]) == ("no-cache", '"v2"')
    [report] = (await client.first_report(second)).reports
    assert (report.saved, report.not_modified) == (True, True)
    assert _versions(client.store.history) == [2]


class _OwnFetcher(DataFetcher):
    """A caller's own data fetcher, which does not know of validators."""

    def __init__(self, sources: _HeldSources) -> None:
        super().__init__()
        self._sources = sources

    @override
    async def handle_url(  # ty: ignore[incompatible-method-override]  # written before validators
        self,
        url: str | None,
        config: FetcherConfig | dict[str, Any] | None = None,
        data: JsonableValue | None = None,
    ) -> JsonableValue:
        return await self._sources.handle_url(url, config, data)


@pytest.mark.asyncio
async def test_a_callers_own_handle_url_gets_the_header_in_the_config(
    client: _NotingClient, clock: LoopClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client.updater, "_data_fetcher", _OwnFetcher(client.sources))

    first, again = await client.outdate(_with_config(_entry(ALICE, PATH), CONDITIONAL), clock)

    assert client.config(first) == {}
    assert client.config(again) == {"headers": ASKS_ANEW}


class _KeepingWorld(_World):
    """Its source keeps its answer to each update's request, and gives it at once if asked again.

    Asked for a new one, it makes one. Its first answer to a request may come any time after the
    data was read, and those that were asked for first come first.
    """

    _client: _NotingClient

    def __init__(self, seed: int, client: _NotingClient, clock: LoopClock) -> None:
        super().__init__(seed, client, clock, "repeats itself")
        self._given: set[object] = set()

    @override
    async def step(self) -> None:
        fetches = self._client.sources.under_way()
        event = self._random.choice(["change", "read", "answer", "wait", "wait"])
        if event == "change" or not fetches:
            await self._change()
        elif event == "read":
            self._answer_to(self._random.choice(fetches))
        elif event == "answer":
            self.end(fetches[0])
        else:
            self._clock.advance(2 * PATIENCE)
        await loop_turns()
        for fetch in self._client.sources.under_way():
            if self._request(fetch) in self._given:
                self.end(fetch)
        await loop_turns()

    @override
    def end(self, fetch: _Fetch, *, fails: bool = False) -> None:
        super().end(fetch, fails=fails)
        self._given.add(self._request(fetch))

    @override
    def _answer_to(self, fetch: _Fetch) -> dict[str, Any]:
        return self._read.setdefault(self._request(fetch), self._document(fetch.url))

    def _request(self, fetch: _Fetch) -> object:
        """What it keeps an answer for: a fetch that asks for a new one is no request it knows."""
        headers = self._client.headers(fetch)
        return fetch if headers.get("Cache-Control") == "no-cache" else headers["update"]


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", range(40))
async def test_no_kept_answer_brings_an_older_value_back_in_whatever_order_they_come(
    client: _NotingClient, clock: LoopClock, seed: int
) -> None:
    world = _KeepingWorld(seed, client, clock)
    for _ in range(80):
        await world.step()
    await world.settle()

    for name in world.names:
        versions = _versions(client.store.history, name)
        assert versions == sorted(versions), f"seed {seed}: {name}"
        assert versions[-1:] == _versions([world.document], name), f"seed {seed}: {name}"
    _assert_each_saved_once(client, list(world.sent))
