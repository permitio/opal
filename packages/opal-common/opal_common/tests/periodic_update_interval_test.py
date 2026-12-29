"""A data source's ``periodic_update_interval`` is at least one second.

opal-client fetches an entry with an interval again every that many
seconds. Whoever writes a data sources config could set 0, or a fraction of
a second, and make every client fetch in a tight loop. An interval below
the minimum is raised to it, with a warning, wherever the config is read:
opal-server's ``OPAL_DATA_CONFIG_SOURCES`` and scope data, and opal-client.
A config is never refused for it, so a client still loads one written
before.
"""

import math

import pytest
from opal_common.schemas.data import (
    MIN_PERIODIC_UPDATE_INTERVAL,
    DataSourceConfig,
    DataSourceEntryWithPollingInterval,
)
from opal_common.tests.log_capture import capture_records, starting_with

URL = "https://data.example.com/users"
_WARNING = "periodic_update_interval"


def _entry(interval: float | None) -> DataSourceEntryWithPollingInterval:
    return DataSourceEntryWithPollingInterval(url=URL, periodic_update_interval=interval)


@pytest.mark.parametrize("interval", [0, 0.0001, 0.5, -3, math.nan, -math.inf])
def test_an_interval_below_the_minimum_is_raised_to_it_with_a_warning(interval: float) -> None:
    with capture_records() as logs:
        entry = _entry(interval)
    assert entry.periodic_update_interval == MIN_PERIODIC_UPDATE_INTERVAL == 1.0
    [line] = starting_with(logs.emitted, _WARNING)
    assert line["level"].name == "WARNING"
    assert "at least 1 second" in line["message"]
    assert "data.example.com" not in line["message"]


@pytest.mark.parametrize("interval", [None, 1, 1.0, 30, 3600.5, math.inf])
def test_an_interval_at_or_above_the_minimum_is_kept(interval: float | None) -> None:
    with capture_records() as logs:
        entry = _entry(interval)
    assert entry.periodic_update_interval == interval
    assert not starting_with(logs.emitted, _WARNING)


def test_a_config_with_a_low_interval_still_loads() -> None:
    config = DataSourceConfig.model_validate_json(
        f'{{"entries": [{{"url": "{URL}", "periodic_update_interval": 0}}, '
        f'{{"url": "{URL}", "periodic_update_interval": 60}}]}}'
    )
    assert [e.periodic_update_interval for e in config.entries] == [1.0, 60]
