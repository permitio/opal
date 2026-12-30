"""The remote check: what a repository's list of its branches says about our clone."""

import math

import pytest
from opal_server.config import opal_server_config
from opal_server.scopes.remote_check import remote_check_interval


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0.0, 0.0),
        (-5.0, 0.0),
        (math.nan, 0.0),
        (math.inf, 0.0),
        (30.0, 30.0),
        ("soon", 0.0),
        (None, 0.0),
    ],
)
def test_the_interval_reads_off_unless_positive_and_finite(
    monkeypatch: pytest.MonkeyPatch, value: object, expected: float
) -> None:
    """A value no check can be timed with is off, one assigned at runtime too."""
    monkeypatch.setattr(opal_server_config, "SCOPES_REMOTE_CHECK_INTERVAL", value)
    assert remote_check_interval() == expected


def test_the_check_is_off_by_default() -> None:
    """With the check on, a server takes commits nobody asked it to: never a default."""
    assert opal_server_config.entries["SCOPES_REMOTE_CHECK_INTERVAL"].default == 0.0
