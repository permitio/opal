"""A setting with a fixed set of values, such as a log level, takes them in any case.

It also takes them with surrounding spaces, and reads as the value's own
spelling. An empty value counts as unset.

Any other value ends the process with an error that names the setting's
environment variable, the value and the accepted values.
"""

from typing import TYPE_CHECKING

import pytest
from loguru import logger
from opal_common.confi import Confi, confi
from opal_common.config import LOG_LEVELS, OpalCommonConfig
from opal_common.tests.keyless_start import print_config

if TYPE_CHECKING:
    from pathlib import Path

COLOURS = ("red", "GREEN", "Blue")


class _ChoicesConfig(Confi):
    COLOUR = confi.choice("COLOUR", COLOURS, "red")


def _load(monkeypatch: pytest.MonkeyPatch, **env: str) -> _ChoicesConfig:
    for key, value in env.items():
        monkeypatch.setenv(f"SAMPLE_{key}", value)
    return _ChoicesConfig(prefix="SAMPLE_")


def _load_error(monkeypatch: pytest.MonkeyPatch, **env: str) -> str:
    """The message of the error that ends the process on loading env."""
    with pytest.raises(SystemExit) as stopped:
        _load(monkeypatch, **env)
    return str(stopped.value)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("red", "red"),
        ("RED", "red"),
        ("green", "GREEN"),
        ("bLuE", "Blue"),
        ("  Green\t", "GREEN"),
    ],
)
def test_a_value_in_any_case_reads_as_the_choice_s_own_spelling(
    monkeypatch: pytest.MonkeyPatch, raw: str, expected: str
) -> None:
    assert expected == _load(monkeypatch, COLOUR=raw).COLOUR


@pytest.mark.parametrize("raw", ["", "   "])
def test_an_empty_value_gives_the_default(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    assert _load(monkeypatch, COLOUR=raw).COLOUR == "red"


def test_a_setting_that_is_not_set_keeps_its_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SAMPLE_COLOUR", raising=False)

    assert _load(monkeypatch).COLOUR == "red"


@pytest.mark.parametrize("raw", ["purple", "re d", "'red'", "red,green"])
def test_another_value_ends_the_process_naming_the_accepted_values(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    message = _load_error(monkeypatch, COLOUR=raw)

    assert f"SAMPLE_COLOUR={raw!r}" in message
    assert "red, GREEN, Blue" in message
    assert "any case" in message
    assert "\n" not in message


# --- the log levels ----------------------------------------------------------------

LEVEL_SETTINGS = ["LOG_LEVEL", "LOG_FILE_LEVEL"]


def test_the_log_levels_are_loguru_s() -> None:
    for level in LOG_LEVELS:
        assert logger.level(level).name == level


@pytest.mark.parametrize("name", LEVEL_SETTINGS)
def test_a_lower_case_log_level_reads_in_capitals(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv(f"OPAL_{name}", "info")

    loaded = OpalCommonConfig(prefix="OPAL_")

    assert getattr(loaded, name) == "INFO"


@pytest.mark.parametrize("name", LEVEL_SETTINGS)
def test_an_empty_log_level_gives_info(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setenv(f"OPAL_{name}", "")

    assert getattr(OpalCommonConfig(prefix="OPAL_"), name) == "INFO"


@pytest.mark.parametrize("name", LEVEL_SETTINGS)
def test_an_unknown_log_level_ends_the_process_naming_the_levels(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv(f"OPAL_{name}", "verbose")

    with pytest.raises(SystemExit) as stopped:
        OpalCommonConfig(prefix="OPAL_")

    message = str(stopped.value)
    assert f"OPAL_{name}='verbose'" in message
    assert ", ".join(LOG_LEVELS) in message


@pytest.mark.parametrize(
    "package",
    ["opal_client", "opal_server"],
)
def test_print_config_starts_with_a_lower_case_log_level(tmp_path: Path, package: str) -> None:
    result = print_config(tmp_path, package, OPAL_LOG_LEVEL="debug", OPAL_LOG_FILE_LEVEL="warning")

    assert result.returncode == 0, result.stderr
    assert '"LOG_LEVEL": "DEBUG"' in result.stdout
    assert '"LOG_FILE_LEVEL": "WARNING"' in result.stdout


@pytest.mark.parametrize(
    ("option", "expected"),
    [("--log-level=debug", '"LOG_LEVEL": "DEBUG"'), ("--log-level=verbose", None)],
)
def test_the_command_line_option_takes_the_same_values(
    tmp_path: Path, option: str, expected: str | None
) -> None:
    result = print_config(tmp_path, "opal_client", option)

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
    ("raw", "expected"),
    [
        ("aiohttp", "aiohttp"),
        ("httpx", "httpx"),
        ("HTTPX", "httpx"),
        (" Httpx ", "httpx"),
        ("AIOHTTP", "aiohttp"),
        ("", "aiohttp"),
    ],
)
def test_the_http_fetcher_client_is_aiohttp_or_httpx(
    monkeypatch: pytest.MonkeyPatch, raw: str, expected: str
) -> None:
    monkeypatch.setenv("OPAL_HTTP_FETCHER_PROVIDER_CLIENT", raw)

    loaded = OpalCommonConfig(prefix="OPAL_")

    assert expected == loaded.HTTP_FETCHER_PROVIDER_CLIENT


@pytest.mark.parametrize("raw", ["requests", "httpx2", "http", "aiohttp,httpx"])
def test_another_http_fetcher_client_ends_the_process_naming_the_two(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setenv("OPAL_HTTP_FETCHER_PROVIDER_CLIENT", raw)

    with pytest.raises(SystemExit) as stopped:
        OpalCommonConfig(prefix="OPAL_")

    message = str(stopped.value)
    assert f"OPAL_HTTP_FETCHER_PROVIDER_CLIENT={raw!r}" in message
    assert "is not one of aiohttp, httpx" in message
