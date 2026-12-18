"""A boolean setting reads the usual spellings of true and false, in any case
and with surrounding spaces.

Any other value leaves the setting at its default and logs a warning
that names the setting's environment variable.
"""

import logging

import pytest
from opal_common.confi import Confi, confi

FAKE_KEY = "FAKE-KEY-123"
TRUE_VALUES = ["true", "1", "yes", "on", "t", "y"]
FALSE_VALUES = ["false", "0", "no", "off", "f", "n"]
NOT_BOOLEANS = ["enabled", "disabled", "2", "-1", "truee", "o n", "", "   "]


class _FlagsConfig(Confi):
    OFF_BY_DEFAULT = confi.bool("OFF_BY_DEFAULT", False)
    ON_BY_DEFAULT = confi.bool("ON_BY_DEFAULT", True)
    # flagged explicitly
    FLAGGED_SENSITIVE = confi.bool("FLAGGED_SENSITIVE", True, sensitive=True)
    # sensitive by its name
    SKIP_TOKEN_CHECK = confi.bool("SKIP_TOKEN_CHECK", False)


def _load(monkeypatch, **env: str) -> _FlagsConfig:
    for key, value in env.items():
        monkeypatch.setenv(f"SAMPLE_{key}", value)
    return _FlagsConfig(prefix="SAMPLE_")


def _warnings(caplog):
    return [r for r in caplog.records if r.levelno == logging.WARNING]


def _spellings(values):
    """Each value as given, in upper and title case, and padded with spaces."""
    spellings = []
    for value in values:
        spellings += [value, value.upper(), value.title(), f"  {value}\t"]
    return sorted(set(spellings))


@pytest.mark.parametrize("value", _spellings(TRUE_VALUES))
def test_true_spellings_turn_a_setting_on(monkeypatch, caplog, value):
    config = _load(monkeypatch, OFF_BY_DEFAULT=value)

    assert config.OFF_BY_DEFAULT is True
    assert _warnings(caplog) == []


@pytest.mark.parametrize("value", _spellings(FALSE_VALUES))
def test_false_spellings_turn_a_setting_off(monkeypatch, caplog, value):
    config = _load(monkeypatch, ON_BY_DEFAULT=value)

    assert config.ON_BY_DEFAULT is False
    assert _warnings(caplog) == []


@pytest.mark.parametrize("value", NOT_BOOLEANS)
def test_a_value_that_is_not_a_boolean_keeps_the_default(monkeypatch, value):
    config = _load(monkeypatch, OFF_BY_DEFAULT=value, ON_BY_DEFAULT=value)

    assert config.OFF_BY_DEFAULT is False
    assert config.ON_BY_DEFAULT is True


def test_a_value_that_is_not_a_boolean_is_logged_with_the_setting(monkeypatch, caplog):
    _load(monkeypatch, ON_BY_DEFAULT="enabled")

    [warning] = _warnings(caplog)
    message = warning.getMessage()
    assert "SAMPLE_ON_BY_DEFAULT" in message
    assert "'enabled'" in message
    assert "not a boolean" in message
    assert "keeps its default, True" in message


def test_each_setting_that_is_not_a_boolean_is_logged(monkeypatch, caplog):
    _load(monkeypatch, OFF_BY_DEFAULT="enabled", ON_BY_DEFAULT="")

    messages = [w.getMessage() for w in _warnings(caplog)]
    assert len(messages) == 2
    assert any("SAMPLE_OFF_BY_DEFAULT" in m and "'enabled'" in m for m in messages)
    assert any("SAMPLE_ON_BY_DEFAULT" in m and "''" in m for m in messages)


@pytest.mark.parametrize(
    "name, default", [("FLAGGED_SENSITIVE", True), ("SKIP_TOKEN_CHECK", False)]
)
def test_the_value_of_a_sensitive_setting_is_not_logged(
    monkeypatch, caplog, name, default
):
    config = _load(monkeypatch, **{name: FAKE_KEY})

    assert getattr(config, name) is default
    [warning] = _warnings(caplog)
    assert f"SAMPLE_{name}" in warning.getMessage()
    assert "not a boolean" in warning.getMessage()
    assert FAKE_KEY not in caplog.text


def test_a_setting_that_is_not_set_keeps_its_default_without_a_warning(
    monkeypatch, caplog
):
    for key in ["OFF_BY_DEFAULT", "ON_BY_DEFAULT"]:
        monkeypatch.delenv(f"SAMPLE_{key}", raising=False)

    config = _load(monkeypatch)

    assert config.OFF_BY_DEFAULT is False
    assert config.ON_BY_DEFAULT is True
    assert _warnings(caplog) == []


def test_an_eagerly_read_setting_follows_the_same_rules(monkeypatch, caplog):
    """With ``is_model=False`` the builders return the value directly."""
    monkeypatch.setenv("SAMPLE_EAGER_ON", "Yes ")
    monkeypatch.setenv("SAMPLE_EAGER_WRONG", "enabled")
    monkeypatch.setenv("SAMPLE_EAGER_FLAGGED", FAKE_KEY)
    monkeypatch.setenv("SAMPLE_EAGER_TOKEN_CHECK", FAKE_KEY)
    eager = Confi(prefix="SAMPLE_", is_model=False)

    assert eager.bool("EAGER_ON", False) is True
    assert eager.bool("EAGER_WRONG", True) is True
    assert eager.bool("EAGER_FLAGGED", True, sensitive=True) is True
    assert eager.bool("EAGER_TOKEN_CHECK", False) is False
    messages = [w.getMessage() for w in _warnings(caplog)]
    assert len(messages) == 3
    assert "SAMPLE_EAGER_WRONG" in messages[0] and "'enabled'" in messages[0]
    assert "SAMPLE_EAGER_FLAGGED" in messages[1]
    assert "SAMPLE_EAGER_TOKEN_CHECK" in messages[2]
    assert FAKE_KEY not in caplog.text
