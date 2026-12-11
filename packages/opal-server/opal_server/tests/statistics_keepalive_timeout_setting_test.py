"""OPAL_STATISTICS_SERVER_KEEPALIVE_TIMEOUT is a number of seconds, read when
the settings load.

It was read as a string and turned into a number at each use, in the
keepalive task, so a value that is not a number got past the start and failed
there, over and over.
"""

import os

import pytest
from opal_server.config import OpalServerConfig

_KEY = "OPAL_STATISTICS_SERVER_KEEPALIVE_TIMEOUT"


@pytest.fixture(autouse=True)
def no_opal_environment(monkeypatch):
    for name in [name for name in os.environ if name.startswith("OPAL_")]:
        monkeypatch.delenv(name)


def test_a_value_that_is_not_a_number_stops_the_settings_loading(monkeypatch):
    monkeypatch.setenv(_KEY, "twenty")

    with pytest.raises(ValueError, match="twenty"):
        OpalServerConfig(prefix="OPAL_")


@pytest.mark.parametrize(
    "value, seconds", [(None, 20.0), ("20", 20.0), ("7.5", 7.5), ("1e1", 10.0)]
)
def test_the_value_is_read_as_seconds(monkeypatch, value, seconds):
    if value is not None:
        monkeypatch.setenv(_KEY, value)

    timeout = OpalServerConfig(prefix="OPAL_").STATISTICS_SERVER_KEEPALIVE_TIMEOUT

    assert type(timeout) is float
    assert timeout == seconds
