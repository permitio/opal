"""A setting with a fixed set of values, such as a log level, takes them in
any case and with surrounding spaces, and reads as the value's own
spelling. An empty value counts as unset.

Any other value ends the process with an error that names the setting's
environment variable, the value and the accepted values.
"""

import os
import subprocess
import sys

import pytest
from opal_common.confi import Confi, confi
from opal_common.config import LOG_LEVELS, OpalCommonConfig

COLOURS = ("red", "GREEN", "Blue")


class _ChoicesConfig(Confi):
    COLOUR = confi.choice("COLOUR", COLOURS, "red")


def _load(monkeypatch, **env: str) -> _ChoicesConfig:
    for key, value in env.items():
        monkeypatch.setenv(f"SAMPLE_{key}", value)
    return _ChoicesConfig(prefix="SAMPLE_")


def _load_error(monkeypatch, **env: str) -> str:
    """The message of the error that ends the process on loading env."""
    with pytest.raises(SystemExit) as stopped:
        _load(monkeypatch, **env)
    return str(stopped.value)


def _environment_without_settings_folder() -> dict:
    """This process's environment, without a folder of settings files that
    the CLI under test would read."""
    return {k: v for k, v in os.environ.items() if k != "OPAL_CONFIG_FILE_DIR"}


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("red", "red"),
        ("RED", "red"),
        ("green", "GREEN"),
        ("bLuE", "Blue"),
        ("  Green\t", "GREEN"),
    ],
)
def test_a_value_in_any_case_reads_as_the_choice_s_own_spelling(
    monkeypatch, raw, expected
):
    assert _load(monkeypatch, COLOUR=raw).COLOUR == expected


@pytest.mark.parametrize("raw", ["", "   "])
def test_an_empty_value_gives_the_default(monkeypatch, raw):
    assert _load(monkeypatch, COLOUR=raw).COLOUR == "red"


def test_a_setting_that_is_not_set_keeps_its_default(monkeypatch):
    monkeypatch.delenv("SAMPLE_COLOUR", raising=False)

    assert _load(monkeypatch).COLOUR == "red"


@pytest.mark.parametrize("raw", ["purple", "re d", "'red'", "red,green"])
def test_another_value_ends_the_process_naming_the_accepted_values(monkeypatch, raw):
    message = _load_error(monkeypatch, COLOUR=raw)

    assert f"SAMPLE_COLOUR={raw!r}" in message
    assert "red, GREEN, Blue" in message
    assert "any case" in message
    assert "\n" not in message


# --- the log levels ----------------------------------------------------------------

LEVEL_SETTINGS = ["LOG_LEVEL", "LOG_FILE_LEVEL"]


def test_the_log_levels_are_loguru_s():
    from loguru import logger

    for level in LOG_LEVELS:
        assert logger.level(level).name == level


@pytest.mark.parametrize("name", LEVEL_SETTINGS)
@pytest.mark.parametrize("raw", ["info", "Debug", " warning ", "TRACE", "critical"])
def test_a_log_level_in_any_case_reads_in_capitals(monkeypatch, name, raw):
    monkeypatch.setenv(f"OPAL_{name}", raw)

    loaded = OpalCommonConfig(prefix="OPAL_")

    assert getattr(loaded, name) == raw.strip().upper()


@pytest.mark.parametrize("name", LEVEL_SETTINGS)
def test_an_empty_log_level_gives_info(monkeypatch, name):
    monkeypatch.setenv(f"OPAL_{name}", "")

    assert getattr(OpalCommonConfig(prefix="OPAL_"), name) == "INFO"


@pytest.mark.parametrize("name", LEVEL_SETTINGS)
@pytest.mark.parametrize("raw", ["verbose", "warn", "10", "info,debug"])
def test_an_unknown_log_level_ends_the_process_naming_the_levels(
    monkeypatch, name, raw
):
    monkeypatch.setenv(f"OPAL_{name}", raw)

    with pytest.raises(SystemExit) as stopped:
        OpalCommonConfig(prefix="OPAL_")

    message = str(stopped.value)
    assert f"OPAL_{name}={raw!r}" in message
    assert ", ".join(LOG_LEVELS) in message


@pytest.mark.parametrize(
    "package",
    ["opal_client", "opal_server"],
)
def test_print_config_starts_with_a_lower_case_log_level(tmp_path, package):
    pytest.importorskip(f"{package}.cli")

    result = subprocess.run(
        [sys.executable, "-c", f"from {package}.cli import cli; cli()", "print-config"],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=tmp_path,
        env={
            **_environment_without_settings_folder(),
            "OPAL_LOG_LEVEL": "debug",
            "OPAL_LOG_FILE_LEVEL": "warning",
        },
    )

    assert result.returncode == 0, result.stderr
    assert '"LOG_LEVEL": "DEBUG"' in result.stdout
    assert '"LOG_FILE_LEVEL": "WARNING"' in result.stdout


def test_print_config_exits_with_the_one_line_error_for_an_unknown_level(tmp_path):
    pytest.importorskip("opal_client.cli")

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from opal_client.cli import cli; cli()",
            "print-config",
        ],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=tmp_path,
        env={**_environment_without_settings_folder(), "OPAL_LOG_LEVEL": "verbose"},
    )

    assert result.returncode != 0, result.stdout
    assert "Traceback" not in result.stderr
    [line] = result.stderr.strip().splitlines()
    assert "OPAL_LOG_LEVEL='verbose' is not one of" in line
    assert "Printing configuration values" not in result.stdout


@pytest.mark.parametrize(
    "option, expected",
    [("--log-level=debug", '"LOG_LEVEL": "DEBUG"'), ("--log-level=verbose", None)],
)
def test_the_command_line_option_takes_the_same_values(tmp_path, option, expected):
    pytest.importorskip("opal_client.cli")

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from opal_client.cli import cli; cli()",
            option,
            "print-config",
        ],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=tmp_path,
        env=_environment_without_settings_folder(),
    )

    if expected is None:
        assert result.returncode != 0, result.stdout
        assert "Traceback" not in result.stderr
        assert "--log-level" in result.stderr
        assert "verbose" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert expected in result.stdout


# --- the HTTP fetch provider's client ----------------------------------------------


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("aiohttp", "aiohttp"),
        ("httpx", "httpx"),
        ("HTTPX", "httpx"),
        (" Httpx ", "httpx"),
        ("AIOHTTP", "aiohttp"),
        ("", "aiohttp"),
    ],
)
def test_the_http_fetcher_client_is_aiohttp_or_httpx(monkeypatch, raw, expected):
    monkeypatch.setenv("OPAL_HTTP_FETCHER_PROVIDER_CLIENT", raw)

    loaded = OpalCommonConfig(prefix="OPAL_")

    assert loaded.HTTP_FETCHER_PROVIDER_CLIENT == expected


@pytest.mark.parametrize("raw", ["requests", "httpx2", "http", "aiohttp,httpx"])
def test_another_http_fetcher_client_ends_the_process_naming_the_two(monkeypatch, raw):
    monkeypatch.setenv("OPAL_HTTP_FETCHER_PROVIDER_CLIENT", raw)

    with pytest.raises(SystemExit) as stopped:
        OpalCommonConfig(prefix="OPAL_")

    message = str(stopped.value)
    assert f"OPAL_HTTP_FETCHER_PROVIDER_CLIENT={raw!r}" in message
    assert "is not one of aiohttp, httpx" in message
