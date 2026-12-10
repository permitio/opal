"""A boolean setting reads the usual spellings of true and false, in any case
and with surrounding spaces. An empty value counts as unset.

Any other value ends the process with an error that names the setting's
environment variable and the accepted spellings, and the value unless the
setting is sensitive.
"""

import logging
import os
import subprocess
import sys

import pytest
from opal_common.confi import Confi, confi

FAKE_KEY = "FAKE-KEY-123"
# A typo of "true" that OPAL must refuse, not read as a default.
TYPO = "ture"  # codespell:ignore ture
TRUE_VALUES = ["true", "1", "yes", "on", "t", "y"]
FALSE_VALUES = ["false", "0", "no", "off", "f", "n"]
NOT_BOOLEANS = [TYPO, "enabled", "disabled", "2", "-1", "truee", "o n", "'true'"]
EMPTY_VALUES = ["", "   ", "\t"]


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


def _load_error(monkeypatch, **env: str) -> str:
    """The message of the error that ends the process on loading env."""
    with pytest.raises(SystemExit) as stopped:
        _load(monkeypatch, **env)
    return str(stopped.value)


def _environment_without_settings_folder() -> dict:
    """This process's environment, without a folder of settings files that
    the CLI under test would read."""
    return {k: v for k, v in os.environ.items() if k != "OPAL_CONFIG_FILE_DIR"}


def _warnings(caplog):
    return [r for r in caplog.records if r.levelno >= logging.WARNING]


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


def test_a_typo_ends_the_process_with_an_error_naming_the_variable(monkeypatch, caplog):
    message = _load_error(monkeypatch, ON_BY_DEFAULT=TYPO)

    assert "SAMPLE_ON_BY_DEFAULT" in message
    assert repr(TYPO) in message
    assert "not a boolean" in message
    assert _warnings(caplog) == []


@pytest.mark.parametrize("value", NOT_BOOLEANS)
def test_any_value_that_is_not_a_boolean_ends_the_process(monkeypatch, value):
    message = _load_error(monkeypatch, OFF_BY_DEFAULT=value)

    assert "SAMPLE_OFF_BY_DEFAULT" in message
    assert repr(value) in message


def test_the_error_is_one_line_naming_the_accepted_spellings(monkeypatch):
    message = _load_error(monkeypatch, OFF_BY_DEFAULT="enabled\nnext line")

    assert "\n" not in message
    assert ", ".join(TRUE_VALUES) in message
    assert ", ".join(FALSE_VALUES) in message
    assert "any case" in message


@pytest.mark.parametrize("value", EMPTY_VALUES)
def test_an_empty_value_gives_the_default(monkeypatch, caplog, value):
    config = _load(monkeypatch, OFF_BY_DEFAULT=value, ON_BY_DEFAULT=value)

    assert config.OFF_BY_DEFAULT is False
    assert config.ON_BY_DEFAULT is True
    assert _warnings(caplog) == []


@pytest.mark.parametrize("name", ["FLAGGED_SENSITIVE", "SKIP_TOKEN_CHECK"])
def test_the_error_leaves_out_a_sensitive_setting_s_value(monkeypatch, caplog, name):
    message = _load_error(monkeypatch, **{name: FAKE_KEY})

    assert f"SAMPLE_{name}" in message
    assert "not a boolean" in message
    assert FAKE_KEY not in message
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
    monkeypatch.setenv("SAMPLE_EAGER_EMPTY", "")
    monkeypatch.setenv("SAMPLE_EAGER_WRONG", "enabled")
    monkeypatch.setenv("SAMPLE_EAGER_TOKEN_CHECK", FAKE_KEY)
    eager = Confi(prefix="SAMPLE_", is_model=False)

    assert eager.bool("EAGER_ON", False) is True
    assert eager.bool("EAGER_EMPTY", True) is True
    with pytest.raises(SystemExit, match="SAMPLE_EAGER_WRONG='enabled'"):
        eager.bool("EAGER_WRONG", True)
    with pytest.raises(SystemExit, match="SAMPLE_EAGER_TOKEN_CHECK") as stopped:
        eager.bool("EAGER_TOKEN_CHECK", False)
    assert FAKE_KEY not in str(stopped.value)
    assert _warnings(caplog) == []


@pytest.mark.parametrize(
    "package, variable",
    [
        ("opal_server", "OPAL_AUTH_REQUIRE_EXP"),
        ("opal_client", "OPAL_INLINE_OPA_ENABLED"),
    ],
)
def test_print_config_exits_with_the_one_line_error(tmp_path, package, variable):
    pytest.importorskip(f"{package}.cli")

    result = subprocess.run(
        [sys.executable, "-c", f"from {package}.cli import cli; cli()"]
        + ["print-config"],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=tmp_path,
        env={**_environment_without_settings_folder(), variable: TYPO},
    )

    assert result.returncode != 0, result.stdout
    assert "Traceback" not in result.stderr
    [line] = result.stderr.strip().splitlines()
    assert f"{variable}={TYPO!r} is not a boolean" in line
    assert "Printing configuration values" not in result.stdout
