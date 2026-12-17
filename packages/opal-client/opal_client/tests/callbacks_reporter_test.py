import json
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.callbacks.register import CallbacksRegister
from opal_client.callbacks.reporter import CallbacksReporter, build_callback_payload
from opal_client.config import opal_client_config
from opal_common.config import opal_common_config
from opal_common.fetcher.providers.http_fetch_provider import HttpFetcherConfig
from opal_common.schemas.data import (
    DataEntryReport,
    DataSourceEntry,
    DataSourceEntryWithPollingInterval,
    DataUpdateReport,
)
from opal_common.tests.redaction_fixtures import capture_logs, response_error
from pydantic import BaseModel

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator, Sequence

CALLBACK_URL = "http://callback.example.com/report"
EXTRA_CALLBACK_URL = "http://extra-callback.example.com/report"
SECRET_TOKEN = "Bearer super-secret-token-must-not-leak"


@pytest.fixture
def capture_loguru() -> Iterator[list[str]]:
    """Capture loguru output with serialize=True.

    OPAL's production log sinks can be configured with LOG_SERIALIZE=true, which
    dumps the full record (including ``record["extra"]``) as JSON. That is the
    scenario in which #901 leaked credentials, so the regression sink must
    serialize too — otherwise the default format string hides ``extra`` fields
    and the test passes vacuously.
    """
    with capture_logs() as logs:
        yield logs.serialized


@pytest.mark.asyncio
async def test_report_update_results_does_not_log_fetcher_config(
    capture_loguru: list[str],
) -> None:
    """Regression test for #901: the reporter must not log FetcherConfig.

    HttpFetcherConfig may carry Authorization headers and the full report
    payload (assigned to ``config.data`` just before the log line).
    Only the URLs are safe to log.
    """
    register = CallbacksRegister()
    register.put(
        CALLBACK_URL,
        config=HttpFetcherConfig(headers={"Authorization": SECRET_TOKEN}),
    )

    fetcher = MagicMock()
    fetcher.handle_urls = AsyncMock(return_value=[])
    message_fetcher = _recording_fetcher()

    reporter = CallbacksReporter(
        register=register, data_fetcher=fetcher, message_fetcher=message_fetcher
    )
    report = DataUpdateReport(update_id="test-update", reports=[])

    extra_config = HttpFetcherConfig(headers={"Authorization": SECRET_TOKEN})
    await reporter.report_update_results(
        report=report,
        extra_callbacks=[(EXTRA_CALLBACK_URL, extra_config)],
    )

    combined_log = "\n".join(capture_loguru)
    # the secret token itself must never appear in any log line
    assert SECRET_TOKEN not in combined_log
    # the HttpFetcherConfig repr (which embeds headers and data) must never appear
    assert "HttpFetcherConfig" not in combined_log
    assert "headers=" not in combined_log
    # the URLs themselves are expected in the log line
    assert CALLBACK_URL in combined_log
    assert EXTRA_CALLBACK_URL in combined_log

    # the fetchers must still receive the full (url, config, None) tuple shape
    fetcher.handle_urls.assert_awaited_once()
    message_fetcher.handle_urls.assert_awaited_once()
    fetcher_call = fetcher.handle_urls.await_args
    assert fetcher_call is not None
    forwarded_requests = [
        *fetcher_call.args[0],
        *message_fetcher.handle_urls.await_args.args[0],
    ]
    forwarded_urls = [request[0] for request in forwarded_requests]
    assert forwarded_urls == [CALLBACK_URL, EXTRA_CALLBACK_URL]
    for _, config, sentinel in forwarded_requests:
        assert isinstance(config, HttpFetcherConfig)
        assert config.headers == {"Authorization": SECRET_TOKEN}
        assert sentinel is None


FAKE_KEY = "FAKE-KEY-123"
CREDENTIALED_URL = f"https://user:{FAKE_KEY}@data.example.com/x?token={FAKE_KEY}"


def _report() -> DataUpdateReport:
    return DataUpdateReport(
        update_id="update-1",
        policy_hash="policy-hash",
        user_data={"client": "c1"},
        reports=[
            DataEntryReport(
                entry=DataSourceEntry(
                    url=CREDENTIALED_URL,
                    config={"headers": {"Authorization": f"Bearer {FAKE_KEY}"}},
                    data={"inline": FAKE_KEY},
                    topics=["policy_data"],
                    dst_path="/users",
                ),
                fetched=True,
                saved=True,
                hash="data-hash",
            ),
            DataEntryReport(
                entry=DataSourceEntryWithPollingInterval(
                    url="http://data.example.com/y",
                    config={"headers": {"Authorization": f"Bearer {FAKE_KEY}"}},
                    periodic_update_interval=30,
                ),
                fetched=False,
            ),
        ],
    )


def _recording_fetcher(
    results: Sequence[tuple[str, HttpFetcherConfig, object]] | None = None,
) -> MagicMock:
    fetcher = MagicMock()
    fetcher.handle_urls = AsyncMock(return_value=results or [])
    return fetcher


def _sent_payloads(fetcher: MagicMock) -> list[str]:
    payloads: list[str] = [config.data for _, config, _ in fetcher.handle_urls.await_args.args[0]]
    return payloads


@pytest.mark.asyncio
async def test_callback_payload_omits_entry_config_and_data() -> None:
    register = CallbacksRegister()
    register.put(CALLBACK_URL, config=HttpFetcherConfig())
    fetcher = _recording_fetcher()

    await CallbacksReporter(register, data_fetcher=fetcher).report_update_results(_report())

    (payload,) = _sent_payloads(fetcher)
    assert FAKE_KEY not in payload
    sent = json.loads(payload)
    assert sent["update_id"] == "update-1"
    assert sent["policy_hash"] == "policy-hash"
    assert sent["user_data"] == {"client": "c1"}
    first, second = sent["reports"]
    assert {
        "fetched": True,
        "saved": True,
        "hash": "data-hash",
    }.items() <= first.items()
    assert first["entry"] == {
        "url": "https://***@data.example.com/x?token=***",
        "topics": ["policy_data"],
        "dst_path": "/users",
        "save_method": "PUT",
    }
    # subclass-only entry fields are still sent
    assert second["entry"]["periodic_update_interval"] == 30
    assert "config" not in second["entry"]
    assert "data" not in second["entry"]


@pytest.mark.asyncio
async def test_callback_payload_parses_on_the_receiving_side() -> None:
    """opal-server parses the payload as a DataUpdateReport.

    Other receivers may declare ``config: dict = {}``, which rejects null - so the keys are
    omitted.
    """

    class _Receiver(BaseModel):
        url: str
        config: dict[str, Any] = {}

    register = CallbacksRegister()
    register.put(CALLBACK_URL, config=HttpFetcherConfig())
    fetcher = _recording_fetcher()

    await CallbacksReporter(register, data_fetcher=fetcher).report_update_results(_report())

    (payload,) = _sent_payloads(fetcher)
    parsed = DataUpdateReport.model_validate_json(payload)
    assert parsed.reports[0].entry.config is None
    assert parsed.reports[0].saved is True
    for entry_report in json.loads(payload)["reports"]:
        _Receiver.model_validate(entry_report["entry"])


@pytest.mark.asyncio
async def test_reporting_leaves_registered_configs_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Neither the registered configs nor DEFAULT_UPDATE_CALLBACK_CONFIG may pick up the report.

    GET /callbacks serves the registered configs, and DEFAULT_UPDATE_CALLBACK_CONFIG backs
    every url-only callback.
    """
    default_config = HttpFetcherConfig(method="post")
    monkeypatch.setattr(opal_client_config, "DEFAULT_UPDATE_CALLBACK_CONFIG", default_config)
    register = CallbacksRegister(initial_callbacks=[EXTRA_CALLBACK_URL])
    key = register.put(CALLBACK_URL, config=HttpFetcherConfig(headers={"Authorization": "x"}))
    one_time_config = HttpFetcherConfig()
    fetcher = _recording_fetcher()
    message_fetcher = _recording_fetcher()

    await CallbacksReporter(
        register, data_fetcher=fetcher, message_fetcher=message_fetcher
    ).report_update_results(
        _report(), extra_callbacks=[("http://one-time.example.com", one_time_config)]
    )

    payloads = _sent_payloads(fetcher) + _sent_payloads(message_fetcher)
    assert len(payloads) == 3
    assert all(payloads)
    registered = register.get(key)
    assert registered is not None
    assert registered.config is not None
    assert registered.config.data is None
    assert all(entry.config is not None and entry.config.data is None for entry in register.all())
    assert default_config.data is None
    assert one_time_config.data is None


@pytest.mark.asyncio
async def test_failed_callback_log_omits_auth_header() -> None:
    register = CallbacksRegister()
    register.put(CALLBACK_URL, config=HttpFetcherConfig())
    error = response_error({"Authorization": f"Bearer {FAKE_KEY}"})
    fetcher = _recording_fetcher(results=[(CALLBACK_URL, HttpFetcherConfig(), error)])

    with capture_logs() as logs:
        await CallbacksReporter(register, data_fetcher=fetcher).report_update_results(
            DataUpdateReport(reports=[])
        )

    assert f"Failed to send report to {CALLBACK_URL}" in logs.combined
    assert "info=ClientResponseError: 502" in logs.combined
    assert FAKE_KEY not in logs.combined


@pytest.mark.asyncio
async def test_report_failure_message_omits_exception_text() -> None:
    register = CallbacksRegister()
    register.put(CALLBACK_URL, config=HttpFetcherConfig())
    fetcher = MagicMock()
    fetcher.handle_urls = AsyncMock(side_effect=RuntimeError(CREDENTIALED_URL))

    with capture_logs() as logs:
        await CallbacksReporter(register, data_fetcher=fetcher).report_update_results(
            DataUpdateReport(reports=[])
        )

    record = json.loads(logs.serialized[-1])["record"]
    # the exception is recorded as the record's exception, not in its message
    assert record["message"] == "Failed to execute report_update_results"
    assert record["exception"]["type"] == "RuntimeError"


def test_payload_without_entries_matches_model_dump_json() -> None:
    """Policy updates report no entries.

    Their payload is byte-for-byte what was sent before the entry fields were trimmed.
    """
    report = DataUpdateReport(
        policy_hash="policy-hash", reports=[], user_data={"name": "Zoë", "ratio": 0.5}
    )

    assert build_callback_payload(report) == report.model_dump_json()


async def _html_error(_request: web.Request) -> web.Response:
    return web.Response(status=500, text="<html>internal error</html>", content_type="text/html")


async def _json_error(_request: web.Request) -> web.Response:
    return web.json_response({"error": "callback failed"}, status=500)


@pytest.mark.asyncio
async def test_every_callback_error_response_is_logged() -> None:
    """A non-JSON error body from one callback must not stop the rest from being logged."""
    app = web.Application()
    app.router.add_post("/html", _html_error)
    app.router.add_post("/json", _json_error)
    register = CallbacksRegister()
    register.put(CALLBACK_URL, config=HttpFetcherConfig())

    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        responses = []
        for path in ("/html", "/json"):
            response = await session.post(server.make_url(path))
            await response.read()
            responses.append((str(server.make_url(path)), HttpFetcherConfig(), response))
        fetcher = _recording_fetcher(results=responses)

        with capture_logs() as logs:
            await CallbacksReporter(register, data_fetcher=fetcher).report_update_results(
                DataUpdateReport(reports=[])
            )

    assert "got response code 500 with error: <html>internal error</html>" in logs.combined
    assert "got response code 500 with error: {'error': 'callback failed'}" in logs.combined
    assert "Failed to execute report_update_results" not in logs.combined


# A data update message's own callbacks (extra_callbacks) are the publisher's,
# and go through a fetcher with the entry guard: they may not reach what a data
# source entry may not. The client's own callbacks, the register's and the
# operator's default urls a message names (operator_callbacks), are sent
# wherever they point.


@pytest.mark.asyncio
async def test_only_the_publishers_callbacks_go_to_the_message_fetcher() -> None:
    register = CallbacksRegister()
    register.put(CALLBACK_URL, config=HttpFetcherConfig())
    fetcher = _recording_fetcher()
    message_fetcher = _recording_fetcher()

    await CallbacksReporter(
        register, data_fetcher=fetcher, message_fetcher=message_fetcher
    ).report_update_results(
        DataUpdateReport(reports=[]),
        extra_callbacks=[(EXTRA_CALLBACK_URL, HttpFetcherConfig())],
        operator_callbacks=[("http://default.example.com/report", HttpFetcherConfig())],
    )

    sent = [url for url, _, _ in fetcher.handle_urls.await_args.args[0]]
    assert sent == [CALLBACK_URL, "http://default.example.com/report"]
    sent = [url for url, _, _ in message_fetcher.handle_urls.await_args.args[0]]
    assert sent == [EXTRA_CALLBACK_URL]


class _Hooks:
    """Callback receivers on 127.0.0.1, by path; /redirect?to= redirects."""

    def __init__(self) -> None:
        self.hits: dict[str, int] = {}
        app = web.Application()
        app.router.add_route("*", "/redirect", self._redirect)
        app.router.add_route("*", "/{tail:.*}", self._hook)
        self.server = TestServer(app, host="127.0.0.1")

    @property
    def port(self) -> int:
        port = self.server.port
        assert isinstance(port, int), "the receiver has not started"
        return port

    async def _hook(self, request: web.Request) -> web.Response:
        self.hits[request.path] = self.hits.get(request.path, 0) + 1
        return web.json_response({})

    async def _redirect(self, request: web.Request) -> web.Response:
        return web.Response(status=307, headers={"Location": request.query["to"]})


@pytest_asyncio.fixture
async def hooks() -> AsyncIterator[_Hooks]:
    receiver = _Hooks()
    await receiver.server.start_server()
    try:
        yield receiver
    finally:
        await receiver.server.close()


@pytest_asyncio.fixture
async def store() -> AsyncIterator[_Hooks]:
    """Another receiver on 127.0.0.1, standing for the policy store."""
    receiver = _Hooks()
    await receiver.server.start_server()
    try:
        yield receiver
    finally:
        await receiver.server.close()


@pytest.fixture(params=["aiohttp", "httpx"])
def client(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", request.param)
    for variable in ("HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(variable, raising=False)


def _allow_local(monkeypatch: pytest.MonkeyPatch, *, allowed: bool) -> None:
    monkeypatch.setattr(
        opal_common_config, "DATA_UPDATE_ALLOW_LOCAL_ADDRESSES", allowed, raising=False
    )


POST = HttpFetcherConfig(method="post", process_data=False)


async def _send(reporter: CallbacksReporter, *args: Any, **kwargs: Any) -> None:
    await reporter.start()
    try:
        await reporter.report_update_results(DataUpdateReport(reports=[]), *args, **kwargs)
    finally:
        await reporter.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", [False, True])
# httpx takes the report, a str, as content=; as data= it is deprecated
@pytest.mark.filterwarnings("error:Use 'content=:DeprecationWarning")
@pytest.mark.usefixtures("client")
async def test_a_message_callback_on_a_name_that_resolves_to_loopback(
    hooks: _Hooks, loopback_name: str, monkeypatch: pytest.MonkeyPatch, *, allowed: bool
) -> None:
    """Is not sent, unless local addresses are allowed.

    The guard checks the address the callback's fetch connects to, which its URL does not
    show.
    """
    _allow_local(monkeypatch, allowed=allowed)
    url = f"http://{loopback_name}:{hooks.port}/hook"

    await _send(CallbacksReporter(CallbacksRegister()), [(url, POST)])

    assert hooks.hits == ({"/hook": 1} if allowed else {})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("allowed", "target", "reached"),
    [
        (False, "hooks", {}),
        (True, "hooks", {"/hook": 1}),
        (False, "store", {}),
        (True, "store", {}),
    ],
)
@pytest.mark.usefixtures("origin_not_local")
async def test_a_message_callbacks_redirect(
    hooks: _Hooks,
    store: _Hooks,
    monkeypatch: pytest.MonkeyPatch,
    *,
    allowed: bool,
    target: str,
    reached: dict[str, int],
) -> None:
    """From an allowed host, to localhost or the policy store.

    Followed only to localhost, and only with local addresses allowed. With aiohttp only, as
    httpx follows no redirect.
    """
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", "aiohttp")
    _allow_local(monkeypatch, allowed=allowed)
    monkeypatch.setattr(opal_client_config, "POLICY_STORE_URL", f"http://localhost:{store.port}")
    to = {
        "hooks": f"http://localhost:{hooks.port}/hook",
        "store": f"http://localhost:{store.port}/v1/policies/p",
    }[target]
    url = f"http://127.0.0.1:{hooks.port}/redirect?to={to}"

    await _send(CallbacksReporter(CallbacksRegister()), [(url, POST)])

    assert (hooks.hits, store.hits) == ((reached, {}) if target == "hooks" else ({}, reached))


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", [False, True])
async def test_the_clients_own_callbacks_are_sent_wherever_they_point(
    hooks: _Hooks, monkeypatch: pytest.MonkeyPatch, *, allowed: bool
) -> None:
    """Three kinds of the client's own callbacks, on localhost and on the policy store.

    OPAL_DEFAULT_UPDATE_CALLBACKS, one registered through the callbacks API, and a default
    url a message names, on localhost and on the policy store (the receiver stands for it
    too).
    """
    _allow_local(monkeypatch, allowed=allowed)
    base = f"http://localhost:{hooks.port}"
    monkeypatch.setattr(opal_client_config, "POLICY_STORE_URL", base)
    monkeypatch.setattr(opal_client_config, "DEFAULT_UPDATE_CALLBACK_CONFIG", POST)
    register = CallbacksRegister([f"{base}/default"])
    register.put(f"{base}/registered", HttpFetcherConfig(method="delete"))
    register.put(f"{base}/v1/data/cache_rebuild", HttpFetcherConfig(method="get"))

    await _send(
        CallbacksReporter(register),
        operator_callbacks=[(f"{base}/default", POST)],
    )

    assert hooks.hits == {"/default": 2, "/registered": 1, "/v1/data/cache_rebuild": 1}
