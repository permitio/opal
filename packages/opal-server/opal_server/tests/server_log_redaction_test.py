"""Log sites in opal-server must redact auth.

Covers auth carried in URLs, client reports, git errors and RPC payloads.
The log-site tests check a text sink and a ``serialize=True`` sink: loguru keeps
bound kwargs in ``record["extra"]``, which the JSON sink prints verbatim. They
capture with the patcher ``configure_logs`` installs disabled, so they see what
the call site itself emits; the data-router route tests also run with it on. The
``_report_for_log`` tests call that helper directly. The checks on the test
helpers and the RPC inverse test read fewer sinks, or none.
"""

import asyncio
import json
import logging
import re
import socket
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Never, cast, override

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastapi_websocket_pubsub import PubSubEndpoint
from fastapi_websocket_rpc.logger import get_logger as get_rpc_library_logger
from loguru import logger
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.authentication.signer import JWTSigner
from opal_common.authentication.types import JWTAlgorithm
from opal_common.logger import _scrub_record_message
from opal_common.logging_utils.intercept import InterceptHandler
from opal_common.schemas.data import (
    DataSourceConfig,
    DataUpdateReport,
    ServerDataSourceConfig,
)
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.tests.log_capture import starting_with
from opal_common.tests.redaction_fixtures import (
    CapturedLogs,
    capture_logs,
    response_error,
)
from opal_common.urls import set_url_query_param
from opal_server import server as server_module
from opal_server.config import opal_server_config
from opal_server.data import api as data_api
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.policy.watcher import task as watcher_task_module
from opal_server.redis_utils import RedisDB
from opal_server.tests.scoped_topic_subscriptions_test import (
    AUDIENCE,
    ISSUER,
    PRIVATE_KEY,
    _token,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable, Iterator
    from pathlib import Path

    from fastapi_websocket_pubsub import Topic
    from opal_server.data.data_update_publisher import DataUpdatePublisher

FAKE_USER = "fakeuser"
FAKE_KEY = "FAKE-KEY-123"
FAKE_PASSWORD = "fakepass-FAKE-456"
FAKE_HEADER = "Bearer FAKE-KEY-789"
FAKE_DATA = "FAKE-DATA-PAYLOAD"
CLIENT_JWT = "fake.client.jwt-abcdefghij"

REPORT_URL = f"https://{FAKE_USER}:{FAKE_PASSWORD}@data.example.com/v1?token={FAKE_KEY}&region=eu"
REDACTED_REPORT_URL = "https://***@data.example.com/v1?token=***&region=eu"

PATCHER_STATES = pytest.mark.parametrize("scrub", [False, True], ids=["patcher-off", "patcher-on"])

# The data router's publisher, which neither GET /data/config nor the default callback calls.
_NO_PUBLISHER: object = None


@contextmanager
def _captured_logs() -> Generator[tuple[list[str], list[str]]]:
    with capture_logs() as logs:
        yield logs.text, logs.serialized


@contextmanager
def _captured_logs_with_patcher(*, scrub: bool) -> Generator[CapturedLogs]:
    """Captures as ``capture_logs`` does, with the production patcher on (``scrub``) or off.

    ``capture_logs`` restores the previous patcher on exit either way.
    """
    with capture_logs() as logs:
        if scrub:
            logger.configure(patcher=_scrub_record_message)
        yield logs


def _records(serialized: list[str], prefix: str) -> list[dict[str, Any]]:
    return starting_with([json.loads(line)["record"] for line in serialized], prefix)


def _single_record(logs: CapturedLogs, phrase: str) -> dict[str, Any]:
    """The one record holding ``phrase``, which each sink must have received."""
    assert sum(phrase in line for line in logs.text) == 1, logs.text
    records = _records(logs.serialized, phrase)
    assert len(records) == 1, logs.serialized
    return records[0]


def _assert_sinks_healthy(capfd: pytest.CaptureFixture[str], sink_ids: list[int]) -> None:
    """None of the given sinks failed (loguru prints the failure to stderr and drops the record).

    Keyed by handler id, since handlers other tests leave behind may
    report their own failures.
    """
    assert sink_ids
    err = capfd.readouterr().err
    for sink_id in sink_ids:
        assert f"Logging error in Loguru Handler #{sink_id} ---" not in err, err


def _assert_absent(values: Iterable[str], *outputs: list[str]) -> None:
    for output in outputs:
        joined = "\n".join(output)
        for value in values:
            assert value not in joined, joined


class FakeAuthenticator:
    def __call__(self) -> dict[str, Any]:
        return {}


def _client(data_sources_config: ServerDataSourceConfig) -> TestClient:
    router = data_api.init_data_updates_router(
        cast("DataUpdatePublisher", _NO_PUBLISHER),
        data_sources_config,
        cast("JWTAuthenticator", FakeAuthenticator()),
    )
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def _report_payload(*urls: str) -> dict[str, Any]:
    return {
        "update_id": "fake-update",
        "policy_hash": "fake-policy-hash",
        "user_data": {"tenant": "t-1"},
        "reports": [
            {
                "entry": {
                    "url": url,
                    "config": {"headers": {"Authorization": FAKE_HEADER}},
                    "data": {"k": FAKE_DATA},
                    "topics": ["policy_data"],
                },
                "fetched": True,
                "saved": True,
                "hash": "fake-entry-hash",
            }
            for url in urls
        ],
    }


def _rendered_urls(*urls: str) -> list[str]:
    report = DataUpdateReport.model_validate(_report_payload(*urls))
    rendered = data_api._report_for_log(report)
    return [entry_report["entry"]["url"] for entry_report in rendered["reports"]]


# --- Redis URL (S3) ---------------------------------------------------------


@pytest.mark.asyncio
async def test_redis_connect_log_masks_password() -> None:
    with _captured_logs() as (text, serialized):
        RedisDB(f"redis://fakeuser:{FAKE_PASSWORD}@redis.example.com:6379/0")

    assert any("Connecting to Redis" in line for line in text), text
    assert any(
        re.search(r"redis://\*\*\*@redis\.example\.com:6379", line) for line in serialized
    ), serialized
    _assert_absent([FAKE_PASSWORD], text, serialized)


# --- /data/config redirect log (L2) -----------------------------------------


@pytest.fixture
def redirect_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """GET /data/config redirects to the external source.

    GET /data/config redirects to the external source, as it does with
    OPAL_DATA_CONFIG_EXTERNAL_SOURCE_FETCH false; by default the server
    fetches the config instead (data_config_external_fetch_test.py).
    """
    monkeypatch.setattr(opal_server_config, "DATA_CONFIG_EXTERNAL_SOURCE_FETCH", False)


@PATCHER_STATES
@pytest.mark.usefixtures("redirect_mode")
def test_data_config_redirect_log_masks_external_source_url(
    capfd: pytest.CaptureFixture[str], *, scrub: bool
) -> None:
    """The redirect log line masks the external source's URL.

    With the patcher on, it also masks this line's ``str`` extra, so only
    the patcher-off arm depends on the call site's ``redact_url``.
    """
    external_url = (
        f"https://{FAKE_USER}:{FAKE_PASSWORD}@config.example.com/sources?api_key={FAKE_KEY}"
    )
    client = _client(ServerDataSourceConfig(external_source_url=external_url))

    with _captured_logs_with_patcher(scrub=scrub) as logs:
        response = client.get(
            opal_server_config.DATA_CONFIG_ROUTE,
            headers={"Authorization": f"Bearer {CLIENT_JWT}"},
            follow_redirects=False,
        )

    assert response.status_code == 307
    assert response.headers["location"] == set_url_query_param(external_url, "token", CLIENT_JWT)
    redirected = _single_record(logs, "Source configuration is available at")
    assert redirected["extra"] == {"url": "https://***@config.example.com/sources?api_key=***"}
    _assert_absent(
        [
            FAKE_USER,
            FAKE_PASSWORD,
            FAKE_KEY,
            CLIENT_JWT,
            CLIENT_JWT[:5],
            CLIENT_JWT[5:-5],
            CLIENT_JWT[-5:],
        ],
        logs.text,
        logs.serialized,
    )
    _assert_sinks_healthy(capfd, logs.sink_ids)


WITHOUT_A_BEARER_TOKEN = pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Basic ZmFrZTpmYWtl"}, {"Authorization": "Bearer"}],
    ids=["no-header", "not-bearer", "no-token"],
)
EXTERNAL_SOURCE_URL = "https://config.example.com/sources?region=eu"


def _client_with_auth(data_sources_config: ServerDataSourceConfig) -> TestClient:
    signer = JWTSigner(
        private_key=PRIVATE_KEY,
        public_key=PRIVATE_KEY.public_key(),
        algorithm=JWTAlgorithm.RS256,
        audience=AUDIENCE,
        issuer=ISSUER,
    )
    router = data_api.init_data_updates_router(
        cast("DataUpdatePublisher", _NO_PUBLISHER), data_sources_config, JWTAuthenticator(signer)
    )
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


@WITHOUT_A_BEARER_TOKEN
@pytest.mark.usefixtures("redirect_mode")
def test_data_config_redirect_without_auth_or_a_token_passes_no_token(
    headers: dict[str, str],
) -> None:
    """With authentication off, a request without a bearer token gets no token added.

    With authentication off a request without a bearer token is redirected
    to the external source as configured, with no token added.
    """
    client = _client(ServerDataSourceConfig(external_source_url=EXTERNAL_SOURCE_URL))

    with capture_logs() as logs:
        response = client.get(
            opal_server_config.DATA_CONFIG_ROUTE,
            headers=headers,
            follow_redirects=False,
        )

    assert response.status_code == 307
    assert response.headers["location"] == EXTERNAL_SOURCE_URL
    redirected = _single_record(logs, "Source configuration is available at")
    assert redirected["extra"] == {"url": EXTERNAL_SOURCE_URL}


@WITHOUT_A_BEARER_TOKEN
def test_data_config_redirect_with_auth_and_no_token_is_401(headers: dict[str, str]) -> None:
    client = _client_with_auth(ServerDataSourceConfig(external_source_url=EXTERNAL_SOURCE_URL))

    response = client.get(
        opal_server_config.DATA_CONFIG_ROUTE, headers=headers, follow_redirects=False
    )

    assert response.status_code == 401
    assert "location" not in response.headers


@pytest.mark.usefixtures("redirect_mode")
def test_data_config_redirect_with_auth_passes_the_clients_token() -> None:
    client = _client_with_auth(ServerDataSourceConfig(external_source_url=EXTERNAL_SOURCE_URL))
    token = _token(peer_type="client")

    with capture_logs() as logs:
        response = client.get(
            opal_server_config.DATA_CONFIG_ROUTE,
            headers={"Authorization": f"Bearer {token}"},
            follow_redirects=False,
        )

    assert response.status_code == 307
    assert response.headers["location"] == set_url_query_param(EXTERNAL_SOURCE_URL, "token", token)
    _assert_absent([token, token[:5], token[-5:]], logs.text, logs.serialized)


# --- default update-callback report log (L3) --------------------------------


@PATCHER_STATES
def test_default_callback_report_log_masks_entry_url_and_config(
    capfd: pytest.CaptureFixture[str], *, scrub: bool
) -> None:
    client = _client(ServerDataSourceConfig(config={"entries": []}))

    with _captured_logs_with_patcher(scrub=scrub) as logs:
        response = client.post(
            opal_server_config.DATA_CALLBACK_DEFAULT_ROUTE,
            json=_report_payload(REPORT_URL),
        )

    assert response.status_code == 200
    assert response.json() == {}
    report = _single_record(logs, "Received update report")["extra"]["report"]
    entry = report["reports"][0]["entry"]
    assert entry["url"] == REDACTED_REPORT_URL
    assert "config" not in entry
    assert "data" not in entry
    assert report["update_id"] == "fake-update"
    assert report["policy_hash"] == "fake-policy-hash"
    assert "user_data" not in report
    assert report["user_data_keys"] == ["tenant"]
    _assert_absent(
        [FAKE_USER, FAKE_PASSWORD, FAKE_KEY, FAKE_HEADER, FAKE_DATA, "t-1"],
        logs.text,
        logs.serialized,
    )
    _assert_sinks_healthy(capfd, logs.sink_ids)


@PATCHER_STATES
@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            f"https://{FAKE_USER}:{FAKE_PASSWORD}@data.example.com:99999/v1?token={FAKE_KEY}",
            "https://***@data.example.com:99999/v1?token=***",
        ),
        (
            f"https://{FAKE_USER}:{FAKE_PASSWORD}@[data.example.com/v1?token={FAKE_KEY}",
            "https://***@[data.example.com/v1?token=***",
        ),
        (
            f"https://data.example.com/v1;token={FAKE_KEY}?region=eu",
            "https://data.example.com/v1;token=***?region=eu",
        ),
        (
            f"https://data.example.com/v1?region=eu;token={FAKE_KEY}",
            "https://data.example.com/v1?region=eu;token=***",
        ),
    ],
    ids=["unreadable-port", "unclosed-bracket", "path-parameter", "query-semicolon"],
)
def test_default_callback_report_log_masks_a_token_in_an_odd_url(
    capfd: pytest.CaptureFixture[str], *, scrub: bool, url: str, expected: str
) -> None:
    """The report log masks a token in an odd entry URL, with the patcher on or off.

    The report sits in a dict extra, which the patcher leaves alone, so only
    ``redact_url`` masks its entry URLs.
    """
    client = _client(ServerDataSourceConfig(config=DataSourceConfig(entries=[])))

    with _captured_logs_with_patcher(scrub=scrub) as logs:
        response = client.post(
            opal_server_config.DATA_CALLBACK_DEFAULT_ROUTE,
            json=_report_payload(url),
        )

    assert response.status_code == 200
    report = _single_record(logs, "Received update report")["extra"]["report"]
    assert report["reports"][0]["entry"]["url"] == expected
    _assert_absent([FAKE_PASSWORD, FAKE_KEY], logs.text, logs.serialized)
    _assert_sinks_healthy(capfd, logs.sink_ids)


def test_scrub_patcher_masks_str_extras_only() -> None:
    """The patcher masks the message and ``str`` extras, and leaves a dict extra as logged.

    The patcher masks the message and ``str`` extras; a dict extra reaches a
    ``serialize=True`` sink as logged.

    So a URL inside a dict extra has to be redacted at the call site, as
    ``_report_for_log`` does. If the patcher starts masking nested
    values, the patcher-on arm above needs another carrier that only the
    call site can clean.
    """
    with _captured_logs_with_patcher(scrub=True) as logs:
        logger.info("probe {report}", report={"url": REPORT_URL}, url=REPORT_URL)

    (record,) = _records(logs.serialized, "probe")
    assert record["extra"]["report"] == {"url": REPORT_URL}
    assert record["extra"]["url"] == REDACTED_REPORT_URL
    assert FAKE_PASSWORD not in record["message"]


def test_sink_health_check_detects_a_failing_sink(capfd: pytest.CaptureFixture[str]) -> None:
    def failing_sink(_message: str) -> None:
        msg = "sink failed"
        raise RuntimeError(msg)

    sink_id = logger.add(failing_sink, level="DEBUG")
    try:
        logger.info("probe")
    finally:
        logger.remove(sink_id)

    with pytest.raises(AssertionError, match=f"Handler #{sink_id} ---"):
        _assert_sinks_healthy(capfd, [sink_id - 1, sink_id])


# --- _report_for_log ---------------------------------------------------------


def test_report_for_log_redacts_every_entry() -> None:
    assert _rendered_urls(
        f"https://{FAKE_USER}:{FAKE_PASSWORD}@a.example.com/one?token={FAKE_KEY}",
        f"https://b.example.com/two?api_key={FAKE_KEY}&page=2",
        f"https://c.example.com/three#access_token={FAKE_KEY}",
    ) == [
        "https://***@a.example.com/one?token=***",
        "https://b.example.com/two?api_key=***&page=2",
        "https://c.example.com/three#access_token=***",
    ]


@pytest.mark.parametrize(
    "url",
    [
        "https://data.example.com/v1?region=eu&page=2",
        "https://data.example.com/a%20b?q=%2F",
        "https://data.example.com/v1?",
        "http://[bad",
        "",
    ],
    ids=["plain-params", "percent-encoded", "empty-query", "unparsable", "empty"],
)
def test_report_for_log_leaves_urls_without_auth_unchanged(url: str) -> None:
    assert _rendered_urls(url) == [url]


def test_report_for_log_empty_reports() -> None:
    report = DataUpdateReport(update_id="u", reports=[])

    assert data_api._report_for_log(report) == {
        "update_id": "u",
        "reports": [],
        "policy_hash": None,
        "user_data_keys": [],
    }


def test_report_for_log_drops_config_and_data_keeps_the_rest() -> None:
    report = DataUpdateReport.model_validate(_report_payload(REPORT_URL))
    snapshot = report.model_copy(deep=True)

    rendered = data_api._report_for_log(report)

    (entry_report,) = rendered["reports"]
    assert set(entry_report["entry"]) == {"url", "topics", "dst_path", "save_method"}
    assert entry_report["fetched"] is True
    assert entry_report["saved"] is True
    assert entry_report["hash"] == "fake-entry-hash"
    assert rendered["update_id"] == "fake-update"
    assert rendered["policy_hash"] == "fake-policy-hash"
    assert "user_data" not in rendered
    assert rendered["user_data_keys"] == ["tenant"]
    assert report == snapshot


@pytest.mark.parametrize(
    ("user_data", "keys"),
    [
        ({}, []),
        (
            {"pdp_instance_id": "i-1", "api_key": "api_key_x"},
            ["api_key", "pdp_instance_id"],
        ),
        ({"nested": {"secret": "s"}}, ["nested"]),
    ],
    ids=["empty", "two keys", "nested"],
)
def test_report_for_log_names_only_user_data_keys(
    user_data: dict[str, object], keys: list[str]
) -> None:
    payload = _report_payload(REPORT_URL)
    payload["user_data"] = user_data
    rendered = data_api._report_for_log(DataUpdateReport.model_validate(payload))
    assert rendered["user_data_keys"] == keys
    assert "user_data" not in rendered
    for value in ("i-1", "api_key_x", "secret"):
        assert value not in repr(rendered)


def test_report_for_log_drops_config_and_data_from_every_entry() -> None:
    report = DataUpdateReport.model_validate(_report_payload(REPORT_URL, REPORT_URL))

    rendered = data_api._report_for_log(report)

    assert len(rendered["reports"]) == 2
    for entry_report in rendered["reports"]:
        assert not {"config", "data"} & set(entry_report["entry"])


# --- policy watcher failure log (L8) ----------------------------------------


POLICY_REPO = "git.example.com/org/policy.git"

# Each: an exception a policy source can fail with, and the part of it the
# log line must keep.
WATCHER_ERRORS = pytest.mark.parametrize(
    ("make_error", "kept"),
    [
        (
            lambda: RuntimeError(
                f"fetch failed for https://fakeuser:{FAKE_PASSWORD}@{POLICY_REPO}"
            ),
            f"RuntimeError: fetch failed for https://***@{POLICY_REPO}",
        ),
        (
            lambda: RuntimeError(
                f"fetch failed for https://{POLICY_REPO}?token={FAKE_KEY}&ref=main"
            ),
            f"RuntimeError: fetch failed for https://{POLICY_REPO}?token=***&ref=main",
        ),
        (
            lambda: response_error({"Authorization": FAKE_HEADER}, url=f"https://{POLICY_REPO}"),
            f"ClientResponseError: 502, message='Bad Gateway', url='https://{POLICY_REPO}'",
        ),
        (
            lambda: RuntimeError(f"bundle fetch failed: Authorization: {FAKE_HEADER}"),
            "RuntimeError: bundle fetch failed: Authorization: ***",
        ),
    ],
    ids=["url-userinfo", "url-query-param", "request-headers", "auth-header-text"],
)
WATCHER_SECRETS = [FAKE_PASSWORD, FAKE_KEY, FAKE_HEADER.rsplit(maxsplit=1)[-1]]


@WATCHER_ERRORS
@pytest.mark.asyncio
async def test_policy_watcher_failure_log_masks_remote_auth(
    monkeypatch: pytest.MonkeyPatch, make_error: Callable[[], Exception], kept: str
) -> None:
    monkeypatch.setattr(watcher_task_module.os, "kill", lambda _pid, _sig: None)
    # A failing watcher does not use its endpoint.
    watcher = watcher_task_module.BasePolicyWatcherTask(pubsub_endpoint=PubSubEndpoint())

    with _captured_logs() as (text, serialized):
        await watcher._fail(make_error())

    (failed,) = _records(serialized, "policy watcher failed")
    assert failed["extra"] == {"err": kept}
    _assert_absent(WATCHER_SECRETS, text, serialized)


class _FailingTriggerWatcher(watcher_task_module.BasePolicyWatcherTask):
    def __init__(self, make_error: Callable[[], Exception]) -> None:
        # A webhook reaches the task directly; the endpoint is not used.
        super().__init__(pubsub_endpoint=PubSubEndpoint())
        self._make_error = make_error

    @override
    async def trigger(self, topic: Topic, data: object) -> Never:
        del topic, data  # every trigger fails the same way
        raise self._make_error()


@WATCHER_ERRORS
@pytest.mark.asyncio
async def test_webhook_trigger_failure_log_masks_remote_auth(
    make_error: Callable[[], Exception], kept: str
) -> None:
    """A failed trigger is logged on the next webhook notification."""
    watcher = _FailingTriggerWatcher(make_error)
    await watcher._on_webhook("webhook", {})
    await asyncio.wait(watcher._webhook_tasks)

    with _captured_logs() as (text, serialized):
        await watcher._on_webhook("webhook", {})
    await watcher.stop()

    (failed,) = _records(serialized, "Webhook trigger task failed")
    assert failed["message"] == f"Webhook trigger task failed: {kept}"
    _assert_absent(WATCHER_SECRETS, text, serialized)


# --- scope clone failure logs ------------------------------------------------


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert isinstance(port, int)
    return port


@pytest.mark.parametrize("form", ["private_token", "scp-like"])
@pytest.mark.asyncio
async def test_a_failed_scope_clone_logs_no_private_token_or_scp_password(
    form: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither a private_token nor an scp-like password in a source's URL reaches the log.

    A source whose URL carries GitLab's private_token, or a password in
    git's scp-like form, fails to clone: neither reaches the log (OPAL refuses
    both URLs before git runs).
    """
    for name in ("repos", "repos_last_fetched", "repo_locks", "source_backoff"):
        monkeypatch.setattr(GitPolicyFetcher, name, {})
    if form == "private_token":
        url = f"http://127.0.0.1:{_closed_port()}/o/r.git?private_token={FAKE_KEY}"
    else:
        url = f"deploy:p@ss-{FAKE_KEY}@127.0.0.1:org/r.git"
    source = GitPolicyScopeSource(
        source_type="git", url=url, branch="main", auth=NoAuthData(auth_type="none")
    )
    fetcher = GitPolicyFetcher(tmp_path, "scope-1", source)

    with _captured_logs() as (text, serialized):
        await fetcher.fetch_and_notify_on_changes()

    assert any("Refused to clone" in line for line in text), text
    _assert_absent([FAKE_KEY], text, serialized)


# --- RPC library DEBUG logs (M1) --------------------------------------------


@pytest.fixture
def stdlib_logs_to_loguru() -> Iterator[None]:
    """Route stdlib logging into loguru the way configure_logs() does.

    Route stdlib logging into loguru the way configure_logs() does (root
    handler = InterceptHandler, root level 0), and restore everything after.
    """
    root = logging.getLogger()
    rpc_logger = logging.getLogger(server_module.RPC_LIBRARY_LOGGER_NAME)
    saved_root_level = root.level
    saved_rpc_level = rpc_logger.level
    handler = InterceptHandler()
    root.addHandler(handler)
    root.setLevel(logging.NOTSET)
    rpc_logger.setLevel(logging.NOTSET)
    try:
        yield
    finally:
        root.removeHandler(handler)
        root.setLevel(saved_root_level)
        rpc_logger.setLevel(saved_rpc_level)


def _emit_rpc_library_records() -> None:
    """Emit a DEBUG request record and an INFO lifecycle record from the RPC libraries.

    One DEBUG record shaped like RpcChannel's request log (payload included)
    and one INFO lifecycle record, both from the libraries' own loggers.
    """
    channel_logger = get_rpc_library_logger("RPC_CHANNEL")
    pubsub_logger = get_rpc_library_logger("pubsub.EventNotifier")
    channel_logger.debug(
        "Handling RPC request - %s",
        {"request": {"headers": {"Authorization": FAKE_HEADER}}},
    )
    pubsub_logger.debug("notify %s", {"Authorization": FAKE_HEADER})
    channel_logger.info("Client connected")


@pytest.mark.usefixtures("stdlib_logs_to_loguru")
def test_no_rpc_logs_drops_library_debug_records(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "NO_RPC_LOGS", True)
    server_module.configure_rpc_library_logs()

    with _captured_logs() as (text, serialized):
        _emit_rpc_library_records()

    assert any("Client connected" in line for line in text), text
    # Checked on the record text as well as the header value: the records must
    # be dropped, not just masked.
    assert not any("Handling RPC request" in line for line in text), text
    assert not any("notify" in line for line in text), text
    _assert_absent([FAKE_HEADER], text, serialized)


@pytest.mark.usefixtures("stdlib_logs_to_loguru")
def test_rpc_library_debug_records_flow_when_no_rpc_logs_is_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With NO_RPC_LOGS off, the RPC libraries' DEBUG records reach loguru.

    The inverse, so the test above cannot pass because the records never
    reach loguru in the first place.
    """
    monkeypatch.setattr(opal_server_config, "NO_RPC_LOGS", False)
    server_module.configure_rpc_library_logs()

    with _captured_logs() as (text, _serialized):
        _emit_rpc_library_records()

    assert any("Handling RPC request" in line for line in text), text
    assert any("notify" in line for line in text), text
