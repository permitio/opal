"""The fields of conditional fetches are on the wire only when set.

Peers of every version, a 0.10.0 server, 0.8.x to 0.10.0 clients and the callbacks that take
update reports, see the same messages as before while conditional requests are off. With them on,
the client adds keys that a peer that does not know them ignores.
"""

import json

import pytest
from opal_common.fetcher.conditional import CacheValidators
from opal_common.fetcher.events import FetchEvent, coerce_config_model_to_dict
from opal_common.fetcher.providers.http_fetch_provider import (
    HttpFetcherConfig,
    HttpFetchEvent,
    HttpFetchProvider,
)
from opal_common.schemas.data import (
    CallbackEntry,
    DataEntryReport,
    DataSourceEntry,
    DataUpdateReport,
)
from pydantic import BaseModel

VALIDATORS = CacheValidators(etag='"v1"', last_modified="Thu, 24 Dec 2026 10:00:00 GMT")


def _dumps(model: BaseModel) -> list[dict[str, object]]:
    """The model's python and JSON dumps, as a peer would read them."""
    return [model.model_dump(), model.model_dump(mode="json"), json.loads(model.model_dump_json())]


@pytest.mark.parametrize(
    "config",
    [HttpFetcherConfig(), HttpFetcherConfig(conditional_requests=False)],
    ids=["default", "off"],
)
def test_an_http_config_without_conditional_requests_dumps_as_before(
    config: HttpFetcherConfig,
) -> None:
    for dump in _dumps(config):
        assert "conditional_requests" not in dump
    coerced = coerce_config_model_to_dict(FetchEvent, config)
    assert isinstance(coerced, dict)
    assert "conditional_requests" not in coerced


def test_an_http_config_with_conditional_requests_carries_it() -> None:
    config = HttpFetcherConfig(conditional_requests=True)

    for dump in _dumps(config):
        assert dump["conditional_requests"] is True
    assert coerce_config_model_to_dict(FetchEvent, config) == {
        **dict(HttpFetcherConfig()),
        "conditional_requests": True,
    }
    assert HttpFetcherConfig.model_validate(config.model_dump()).conditional_requests


def test_an_entry_and_a_callback_keep_an_http_config_as_before() -> None:
    entry = DataSourceEntry(url="https://data.example/a", config=HttpFetcherConfig())
    callback = CallbackEntry(url="https://callback.example", config=HttpFetcherConfig())

    assert entry.config is not None
    assert "conditional_requests" not in entry.config
    for dump in _dumps(callback):
        config = dump["config"]
        assert isinstance(config, dict)
        assert "conditional_requests" not in config


def test_an_entry_with_conditional_requests_keeps_it() -> None:
    entry = DataSourceEntry(
        url="https://data.example/a", config=HttpFetcherConfig(conditional_requests=True)
    )

    assert entry.config is not None
    assert entry.config["conditional_requests"] is True
    parsed = DataSourceEntry.model_validate_json(entry.model_dump_json())
    assert parsed.config is not None
    assert parsed.config["conditional_requests"] is True


def test_a_fetch_event_without_validators_dumps_as_before() -> None:
    event = FetchEvent(url="https://data.example/a", fetcher="HttpFetchProvider")

    for dump in _dumps(event):
        assert "validators" not in dump


def test_a_fetch_event_keeps_its_validators_for_the_http_provider() -> None:
    event = FetchEvent(
        url="https://data.example/a",
        fetcher="HttpFetchProvider",
        config={"conditional_requests": True},
        validators=VALIDATORS,
    )

    parsed = HttpFetchProvider(HttpFetchEvent(url=event.url)).parse_event(event)

    assert parsed.validators == VALIDATORS
    assert parsed.config == HttpFetcherConfig(conditional_requests=True)
    assert FetchEvent.model_validate_json(event.model_dump_json()).validators == VALIDATORS


def test_an_entry_report_dumps_as_before_unless_not_modified() -> None:
    entry = DataSourceEntry(url="https://data.example/a")
    saved = DataEntryReport(entry=entry, fetched=True, saved=True, hash="abc")
    not_modified = saved.model_copy(update={"not_modified": True})

    for dump in _dumps(DataUpdateReport(update_id="u1", reports=[saved])):
        reports = dump["reports"]
        assert isinstance(reports, list)
        assert "not_modified" not in reports[0]
    for dump in _dumps(not_modified):
        assert dump["not_modified"] is True
        assert dump["fetched"] is True
        assert dump["saved"] is True


def test_a_report_with_not_modified_is_read_back() -> None:
    report = DataUpdateReport(
        update_id="u1",
        reports=[
            DataEntryReport(
                entry=DataSourceEntry(url="https://data.example/a"),
                fetched=True,
                saved=True,
                hash="abc",
                not_modified=True,
            )
        ],
    )

    parsed = DataUpdateReport.model_validate_json(report.model_dump_json())

    assert parsed.reports[0].not_modified
    assert parsed.reports[0].hash == "abc"


def test_validators_hide_what_fails_to_validate() -> None:
    with pytest.raises(ValueError, match="etag") as refused:
        CacheValidators.model_validate({"etag": 123})

    assert "123" not in str(refused.value)


def test_validators_make_the_headers_of_a_conditional_request() -> None:
    assert VALIDATORS.request_headers() == {
        "If-None-Match": '"v1"',
        "If-Modified-Since": "Thu, 24 Dec 2026 10:00:00 GMT",
    }
    assert CacheValidators(etag='W/"v1"').request_headers() == {"If-None-Match": 'W/"v1"'}
    assert CacheValidators().request_headers() == {}
    assert CacheValidators().is_empty()
    assert not CacheValidators(last_modified="Thu, 24 Dec 2026 10:00:00 GMT").is_empty()
