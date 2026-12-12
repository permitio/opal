"""A number setting reads a whole number (an int setting) or any number (a
float setting), with surrounding spaces. An empty value counts as unset.

Any other value ends the process with a one-line error that names the
setting's environment variable and what to write instead, and the value
unless the setting is sensitive.
"""

import logging
import os
import subprocess
import sys

import pytest
from opal_common.confi import Confi, confi
from opal_common.config import OpalCommonConfig

FAKE_KEY = "FAKE-KEY-123"
NOT_WHOLE_NUMBERS = ["six", "6.5", "6s", "1e3", "0x10", "'6'", "6,000", "nan"]
NOT_NUMBERS = ["fast", "5s", "1,5", "'2.5'", "2.5.1", "e"]
EMPTY_VALUES = ["", "   ", "\t"]


class _NumbersConfig(Confi):
    COUNT = confi.int("COUNT", 6)
    SECONDS = confi.float("SECONDS", 5.0)
    UNSET_COUNT = confi.int("UNSET_COUNT", None)
    UNSET_SECONDS = confi.float("UNSET_SECONDS", None)
    # flagged explicitly
    FLAGGED_SENSITIVE = confi.int("FLAGGED_SENSITIVE", 1, sensitive=True)
    # sensitive by its name
    TOKEN_TTL_SECONDS = confi.float("TOKEN_TTL_SECONDS", 60.0)


def _load(monkeypatch, **env: str) -> _NumbersConfig:
    for key, value in env.items():
        monkeypatch.setenv(f"SAMPLE_{key}", value)
    return _NumbersConfig(prefix="SAMPLE_")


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


@pytest.mark.parametrize(
    "raw, expected", [("7", 7), (" 7\t", 7), ("-1", -1), ("+3", 3), ("0", 0)]
)
def test_an_int_setting_reads_a_whole_number(monkeypatch, caplog, raw, expected):
    count = _load(monkeypatch, COUNT=raw).COUNT

    assert type(count) is int
    assert count == expected
    assert _warnings(caplog) == []


@pytest.mark.parametrize(
    "raw, expected",
    [("2.5", 2.5), (" 2.5 ", 2.5), ("7", 7.0), ("1e1", 10.0), ("-0.5", -0.5)],
)
def test_a_float_setting_reads_a_number(monkeypatch, caplog, raw, expected):
    seconds = _load(monkeypatch, SECONDS=raw).SECONDS

    assert type(seconds) is float
    assert seconds == expected
    assert _warnings(caplog) == []


@pytest.mark.parametrize("raw", NOT_WHOLE_NUMBERS)
def test_an_int_setting_ends_the_process_on_a_value_that_is_not_a_whole_number(
    monkeypatch, raw
):
    message = _load_error(monkeypatch, COUNT=raw)

    assert message.startswith(f"Configuration error: SAMPLE_COUNT={raw!r} ")
    assert "is not a whole number" in message
    assert "such as 6" in message
    assert "leave it empty or unset for the setting's default" in message


@pytest.mark.parametrize("raw", NOT_NUMBERS)
def test_a_float_setting_ends_the_process_on_a_value_that_is_not_a_number(
    monkeypatch, raw
):
    message = _load_error(monkeypatch, SECONDS=raw)

    assert message.startswith(f"Configuration error: SAMPLE_SECONDS={raw!r} ")
    assert "is not a number" in message
    assert "such as 6 or 2.5" in message


@pytest.mark.parametrize("name", ["COUNT", "SECONDS"])
def test_the_error_is_one_line(monkeypatch, name):
    message = _load_error(monkeypatch, **{name: "6\nnext line"})

    assert "\n" not in message


@pytest.mark.parametrize("value", EMPTY_VALUES)
def test_an_empty_value_gives_the_default(monkeypatch, caplog, value):
    config = _load(
        monkeypatch,
        COUNT=value,
        SECONDS=value,
        UNSET_COUNT=value,
        UNSET_SECONDS=value,
    )

    assert config.COUNT == 6
    assert config.SECONDS == 5.0
    assert config.UNSET_COUNT is None
    assert config.UNSET_SECONDS is None
    assert _warnings(caplog) == []


def test_a_setting_that_is_not_set_keeps_its_default(monkeypatch, caplog):
    for key in ["COUNT", "SECONDS", "UNSET_COUNT", "UNSET_SECONDS"]:
        monkeypatch.delenv(f"SAMPLE_{key}", raising=False)

    config = _load(monkeypatch)

    assert config.COUNT == 6
    assert config.SECONDS == 5.0
    assert config.UNSET_COUNT is None
    assert config.UNSET_SECONDS is None
    assert _warnings(caplog) == []


@pytest.mark.parametrize("name", ["FLAGGED_SENSITIVE", "TOKEN_TTL_SECONDS"])
def test_the_error_leaves_out_a_sensitive_setting_s_value(monkeypatch, caplog, name):
    message = _load_error(monkeypatch, **{name: FAKE_KEY})

    assert message.startswith(f"Configuration error: SAMPLE_{name} is not a")
    assert FAKE_KEY not in message
    assert FAKE_KEY not in caplog.text


def test_an_eagerly_read_setting_follows_the_same_rules(monkeypatch, caplog):
    """With ``is_model=False`` the builders return the value directly."""
    monkeypatch.setenv("SAMPLE_EAGER_COUNT", " 3 ")
    monkeypatch.setenv("SAMPLE_EAGER_EMPTY", "")
    monkeypatch.setenv("SAMPLE_EAGER_WRONG", "fast")
    monkeypatch.setenv("SAMPLE_EAGER_TOKEN_TTL", FAKE_KEY)
    eager = Confi(prefix="SAMPLE_", is_model=False)

    assert eager.int("EAGER_COUNT", 6) == 3
    assert eager.float("EAGER_EMPTY", 5.0) == 5.0
    with pytest.raises(SystemExit, match="SAMPLE_EAGER_WRONG='fast' is not a number"):
        eager.float("EAGER_WRONG", 5.0)
    with pytest.raises(SystemExit, match="SAMPLE_EAGER_TOKEN_TTL is not a") as stopped:
        eager.int("EAGER_TOKEN_TTL", 60)
    assert FAKE_KEY not in str(stopped.value)
    assert _warnings(caplog) == []


# --- OPAL's own settings -----------------------------------------------------------


@pytest.mark.parametrize(
    "name, raw, problem",
    [
        ("FETCHING_WORKER_COUNT", "six", "is not a whole number"),
        ("HTTP_FETCHER_TIMEOUT", "fast", "is not a number"),
    ],
)
def test_an_opal_number_setting_names_itself_when_it_cannot_be_read(
    monkeypatch, name, raw, problem
):
    monkeypatch.setenv(f"OPAL_{name}", raw)

    with pytest.raises(SystemExit) as stopped:
        OpalCommonConfig(prefix="OPAL_")

    assert f"OPAL_{name}={raw!r} {problem}" in str(stopped.value)


def test_an_empty_opal_number_setting_gives_its_default(monkeypatch):
    monkeypatch.setenv("OPAL_FETCHING_WORKER_COUNT", "")
    monkeypatch.setenv("OPAL_HTTP_FETCHER_TIMEOUT", " ")

    loaded = OpalCommonConfig(prefix="OPAL_")

    assert loaded.FETCHING_WORKER_COUNT == 6
    assert loaded.HTTP_FETCHER_TIMEOUT == 5


def _print_config(tmp_path, package: str, **env: str) -> subprocess.CompletedProcess:
    pytest.importorskip(f"{package}.cli")
    return subprocess.run(
        [sys.executable, "-c", f"from {package}.cli import cli; cli()", "print-config"],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=tmp_path,
        env={**_environment_without_settings_folder(), **env},
    )


@pytest.mark.parametrize(
    "package, variable, raw, problem",
    [
        ("opal_client", "OPAL_FETCHING_WORKER_COUNT", "six", "is not a whole number"),
        ("opal_server", "OPAL_HTTP_FETCHER_TIMEOUT", "fast", "is not a number"),
    ],
)
def test_print_config_exits_with_the_one_line_error(
    tmp_path, package, variable, raw, problem
):
    result = _print_config(tmp_path, package, **{variable: raw})

    assert result.returncode == 1, result.stdout
    assert "Traceback" not in result.stderr
    [line] = result.stderr.strip().splitlines()
    assert line.startswith(f"Configuration error: {variable}={raw!r} {problem}. ")
    assert "Printing configuration values" not in result.stdout


def test_print_config_leaves_out_a_sensitive_number_setting_s_value(tmp_path):
    variable = "OPAL_AUTH_MAX_TOKEN_TTL_SECONDS"

    result = _print_config(tmp_path, "opal_server", **{variable: FAKE_KEY})

    assert result.returncode == 1, result.stdout
    [line] = result.stderr.strip().splitlines()
    assert line.startswith(f"Configuration error: {variable} is not a whole number. ")
    assert FAKE_KEY not in result.stderr + result.stdout


def test_print_config_shows_the_default_for_an_empty_number_setting(tmp_path):
    result = _print_config(
        tmp_path,
        "opal_client",
        OPAL_FETCHING_WORKER_COUNT="",
        OPAL_HTTP_FETCHER_TIMEOUT="",
    )

    assert result.returncode == 0, result.stderr
    assert '"FETCHING_WORKER_COUNT": "6"' in result.stdout
    assert '"HTTP_FETCHER_TIMEOUT": "5' in result.stdout
