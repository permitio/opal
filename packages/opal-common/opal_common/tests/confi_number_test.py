"""A number setting reads a whole number (an int setting) or any number (a float setting).

It reads them with surrounding spaces too. An empty value counts as unset. A
float setting may take finite numbers only, or numbers above a bound only,
from the environment and from its command-line option alike.

Any other value ends the process with a one-line error that names the
setting's environment variable and what to write instead, and the value
unless the setting is sensitive.
"""

import logging
from pathlib import Path

import pytest
from click.testing import CliRunner
from opal_common.confi import Confi, confi
from opal_common.config import LOG_LEVELS, OpalCommonConfig
from opal_common.tests.keyless_start import print_config

FAKE_KEY = "FAKE-KEY-123"
# A typo of "true" that OPAL must refuse, not read as a default.
TYPO = "ture"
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


def _load(monkeypatch: pytest.MonkeyPatch, **env: str) -> _NumbersConfig:
    for key, value in env.items():
        monkeypatch.setenv(f"SAMPLE_{key}", value)
    return _NumbersConfig(prefix="SAMPLE_")


def _load_error(monkeypatch: pytest.MonkeyPatch, **env: str) -> str:
    """The message of the error that ends the process on loading env."""
    with pytest.raises(SystemExit) as stopped:
        _load(monkeypatch, **env)
    return str(stopped.value)


def _warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.parametrize(
    ("raw", "expected"), [("7", 7), (" 7\t", 7), ("-1", -1), ("+3", 3), ("0", 0)]
)
def test_an_int_setting_reads_a_whole_number(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, raw: str, expected: int
) -> None:
    count = _load(monkeypatch, COUNT=raw).COUNT

    assert type(count) is int
    assert count == expected
    assert _warnings(caplog) == []


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("2.5", 2.5), (" 2.5 ", 2.5), ("7", 7.0), ("1e1", 10.0), ("-0.5", -0.5)],
)
def test_a_float_setting_reads_a_number(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, raw: str, expected: float
) -> None:
    seconds = _load(monkeypatch, SECONDS=raw).SECONDS

    assert type(seconds) is float
    assert seconds == expected
    assert _warnings(caplog) == []


@pytest.mark.parametrize("raw", NOT_WHOLE_NUMBERS)
def test_an_int_setting_ends_the_process_on_a_value_that_is_not_a_whole_number(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    message = _load_error(monkeypatch, COUNT=raw)

    assert message.startswith(f"Configuration error: SAMPLE_COUNT={raw!r} ")
    assert "is not a whole number" in message
    assert "such as 6" in message
    assert "leave it empty or unset for the setting's default" in message


@pytest.mark.parametrize("raw", NOT_NUMBERS)
def test_a_float_setting_ends_the_process_on_a_value_that_is_not_a_number(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    message = _load_error(monkeypatch, SECONDS=raw)

    assert message.startswith(f"Configuration error: SAMPLE_SECONDS={raw!r} ")
    assert "is not a number" in message
    assert "such as 6 or 2.5" in message


@pytest.mark.parametrize("name", ["COUNT", "SECONDS"])
def test_the_error_is_one_line(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    message = _load_error(monkeypatch, **{name: "6\nnext line"})

    assert "\n" not in message


@pytest.mark.parametrize("value", EMPTY_VALUES)
def test_an_empty_value_gives_the_default(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, value: str
) -> None:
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


def test_a_setting_that_is_not_set_keeps_its_default(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    for key in ["COUNT", "SECONDS", "UNSET_COUNT", "UNSET_SECONDS"]:
        monkeypatch.delenv(f"SAMPLE_{key}", raising=False)

    config = _load(monkeypatch)

    assert config.COUNT == 6
    assert config.SECONDS == 5.0
    assert config.UNSET_COUNT is None
    assert config.UNSET_SECONDS is None
    assert _warnings(caplog) == []


@pytest.mark.parametrize("name", ["FLAGGED_SENSITIVE", "TOKEN_TTL_SECONDS"])
def test_the_error_leaves_out_a_sensitive_setting_s_value(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    message = _load_error(monkeypatch, **{name: FAKE_KEY})

    assert message.startswith(f"Configuration error: SAMPLE_{name} is not a")
    assert FAKE_KEY not in message
    assert FAKE_KEY not in caplog.text


def test_an_eagerly_read_setting_follows_the_same_rules(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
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


# --- a float setting with a range ---------------------------------------------------


class _RangedConfig(Confi):
    TIMEOUT = confi.float("TIMEOUT", 5.0, finite=True, above=0)
    SETTLE = confi.float("SETTLE", 2.0, finite=True)
    LIMIT = confi.float("LIMIT", 0.0, finite=True, at_least=0)
    SHARE = confi.float("SHARE", 1.0, at_least=0.5)


def _load_ranged(monkeypatch: pytest.MonkeyPatch, **env: str) -> _RangedConfig:
    for key, value in env.items():
        monkeypatch.setenv(f"SAMPLE_{key}", value)
    return _RangedConfig(prefix="SAMPLE_")


@pytest.mark.parametrize(
    ("name", "raw", "expected"),
    [
        ("TIMEOUT", "0.5", 0.5),
        ("TIMEOUT", " 1e3 ", 1000.0),
        ("SETTLE", "0", 0.0),
        ("SETTLE", "-1", -1.0),
        ("SETTLE", "1e300", 1e300),
        ("LIMIT", "0", 0.0),
        ("LIMIT", "2.5", 2.5),
        ("SHARE", "0.5", 0.5),
        ("SHARE", "inf", float("inf")),
    ],
)
def test_a_float_setting_with_a_range_reads_a_number_in_it(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    name: str,
    raw: str,
    expected: float,
) -> None:
    assert getattr(_load_ranged(monkeypatch, **{name: raw}), name) == expected
    assert _warnings(caplog) == []


@pytest.mark.parametrize(
    ("name", "raw", "numbers"),
    [
        ("TIMEOUT", "0", "a finite number above 0"),
        ("TIMEOUT", "-1", "a finite number above 0"),
        ("TIMEOUT", "inf", "a finite number above 0"),
        ("TIMEOUT", "nan", "a finite number above 0"),
        ("TIMEOUT", "1e309", "a finite number above 0"),
        ("SETTLE", "inf", "a finite number"),
        ("SETTLE", "-Infinity", "a finite number"),
        ("SETTLE", "NaN", "a finite number"),
        ("LIMIT", "-0.1", "a finite number of 0 or more"),
        ("LIMIT", "inf", "a finite number of 0 or more"),
        ("LIMIT", "nan", "a finite number of 0 or more"),
        ("SHARE", "0.4", "a number of 0.5 or more"),
        ("SHARE", "nan", "a number of 0.5 or more"),
    ],
)
def test_a_float_setting_ends_the_process_on_a_number_outside_its_range(
    monkeypatch: pytest.MonkeyPatch, name: str, raw: str, numbers: str
) -> None:
    with pytest.raises(SystemExit) as stopped:
        _load_ranged(monkeypatch, **{name: raw})

    assert str(stopped.value) == (
        f"Configuration error: SAMPLE_{name}={raw!r} is not {numbers}. Set it to "
        f"{numbers}, or leave it empty or unset for the setting's default."
    )


def test_an_empty_ranged_setting_gives_its_default(monkeypatch: pytest.MonkeyPatch) -> None:
    loaded = _load_ranged(monkeypatch, TIMEOUT=" ", SETTLE="")

    assert (loaded.TIMEOUT, loaded.SETTLE) == (5.0, 2.0)


@pytest.mark.parametrize(
    ("args", "timeout"),
    [([], 5.0), (["--timeout", "2.5"], 2.5), (["--settle", "-1"], 5.0)],
)
def test_the_command_line_option_takes_a_number_in_the_range(
    args: list[str], timeout: float
) -> None:
    loaded = _RangedConfig(prefix="SAMPLE_")

    result = CliRunner().invoke(loaded.get_cli_object(), args)

    assert result.exit_code == 0, result.output
    assert timeout == loaded.TIMEOUT


@pytest.mark.parametrize(
    ("args", "refusal"),
    [
        (["--timeout", "0"], "'0' is not a finite number above 0."),
        (["--timeout", "nan"], "'nan' is not a finite number above 0."),
        (["--settle", "inf"], "'inf' is not a finite number."),
        (["--limit", "-1"], "'-1' is not a finite number of 0 or more."),
        (["--timeout", "fast"], "'fast' is not a valid float."),
    ],
)
def test_the_command_line_option_refuses_a_number_outside_the_range(
    args: list[str], refusal: str
) -> None:
    loaded = _RangedConfig(prefix="SAMPLE_")

    result = CliRunner().invoke(loaded.get_cli_object(), args)

    assert result.exit_code == 2, result.output
    assert refusal in result.output
    assert (loaded.TIMEOUT, loaded.SETTLE) == (5.0, 2.0)


# --- OPAL's own settings -----------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "raw", "problem"),
    [
        ("FETCHING_WORKER_COUNT", "six", "is not a whole number"),
        ("HTTP_FETCHER_TIMEOUT", "fast", "is not a number"),
    ],
)
def test_an_opal_number_setting_names_itself_when_it_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, name: str, raw: str, problem: str
) -> None:
    monkeypatch.setenv(f"OPAL_{name}", raw)

    with pytest.raises(SystemExit) as stopped:
        OpalCommonConfig(prefix="OPAL_")

    assert f"OPAL_{name}={raw!r} {problem}" in str(stopped.value)


def test_an_empty_opal_number_setting_gives_its_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPAL_FETCHING_WORKER_COUNT", "")
    monkeypatch.setenv("OPAL_HTTP_FETCHER_TIMEOUT", " ")

    loaded = OpalCommonConfig(prefix="OPAL_")

    assert loaded.FETCHING_WORKER_COUNT == 6
    assert loaded.HTTP_FETCHER_TIMEOUT == 5


@pytest.mark.parametrize("raw", ["0", "-1", "inf", "nan", "1e309"])
def test_an_http_fetcher_timeout_not_above_0_ends_the_process_naming_it(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    """Aiohttp took 0 or less as no timeout and failed each fetch on inf.

    httpx failed each fetch on 0 or less and on nan.
    """
    monkeypatch.setenv("OPAL_HTTP_FETCHER_TIMEOUT", raw)

    with pytest.raises(SystemExit) as stopped:
        OpalCommonConfig(prefix="OPAL_")

    assert str(stopped.value).startswith(
        f"Configuration error: OPAL_HTTP_FETCHER_TIMEOUT={raw!r} is not a finite number above 0. "
    )


@pytest.mark.parametrize("raw", ["-1", "inf", "nan"])
def test_a_second_request_after_less_than_0_seconds_ends_the_process_naming_it(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setenv("OPAL_HTTP_FETCHER_SECOND_REQUEST_AFTER", raw)

    with pytest.raises(SystemExit) as stopped:
        OpalCommonConfig(prefix="OPAL_")

    assert str(stopped.value).startswith(
        f"Configuration error: OPAL_HTTP_FETCHER_SECOND_REQUEST_AFTER={raw!r} is not a finite "
        "number of 0 or more. "
    )


@pytest.mark.parametrize("raw", ["", "0"])
def test_the_second_request_is_off_unless_it_is_set(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setenv("OPAL_HTTP_FETCHER_SECOND_REQUEST_AFTER", raw)

    assert OpalCommonConfig(prefix="OPAL_").HTTP_FETCHER_SECOND_REQUEST_AFTER == 0


@pytest.mark.parametrize("raw", ["inf", "nan", "1e309"])
def test_a_broadcast_resync_settle_that_is_not_finite_ends_the_process(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    """Inf made the first recovery after a broadcaster gap sleep for good.

    That held back the buffered broadcasts and the clients' resync.
    """
    server_config = pytest.importorskip("opal_server.config")
    monkeypatch.setenv("OPAL_BROADCAST_RESYNC_SETTLE_SECONDS", raw)

    with pytest.raises(SystemExit) as stopped:
        server_config.OpalServerConfig(prefix="OPAL_")

    assert str(stopped.value).startswith(
        f"Configuration error: OPAL_BROADCAST_RESYNC_SETTLE_SECONDS={raw!r} "
        "is not a finite number. "
    )


def test_a_broadcast_resync_settle_below_0_still_loads(monkeypatch: pytest.MonkeyPatch) -> None:
    """0 or less is no wait."""
    server_config = pytest.importorskip("opal_server.config")
    monkeypatch.setenv("OPAL_BROADCAST_RESYNC_SETTLE_SECONDS", "-1")

    loaded = server_config.OpalServerConfig(prefix="OPAL_")

    assert loaded.BROADCAST_RESYNC_SETTLE_SECONDS == -1.0


@pytest.mark.parametrize(
    ("package", "variable", "raw", "problem", "sensitive"),
    [
        (
            "opal_client",
            "OPAL_FETCHING_WORKER_COUNT",
            "six",
            "is not a whole number",
            False,
        ),
        ("opal_server", "OPAL_HTTP_FETCHER_TIMEOUT", "fast", "is not a number", False),
        (
            "opal_server",
            "OPAL_STATISTICS_SERVER_KEEPALIVE_TIMEOUT",
            "0",
            "is not a finite number above 0",
            False,
        ),
        ("opal_server", "OPAL_AUTH_REQUIRE_EXP", TYPO, "is not a boolean", False),
        ("opal_client", "OPAL_INLINE_OPA_ENABLED", TYPO, "is not a boolean", False),
        (
            "opal_client",
            "OPAL_DATA_TOPICS",
            "['policy_data', 'tenant_1']",
            "starts with [ but is not a JSON array of strings",
            False,
        ),
        (
            "opal_client",
            "OPAL_LOG_LEVEL",
            "verbose",
            f"is not one of {', '.join(LOG_LEVELS)}",
            False,
        ),
        (
            "opal_server",
            "OPAL_AUTH_MAX_TOKEN_TTL_SECONDS",
            FAKE_KEY,
            "is not a whole number",
            True,
        ),
    ],
)
def test_print_config_exits_with_the_one_line_error(
    tmp_path: Path, package: str, variable: str, raw: str, problem: str, *, sensitive: bool
) -> None:
    """A setting of any kind that the CLI cannot read ends it with status 1 and one line on stderr.

    That line names the variable, and its value unless the setting is
    sensitive, before anything is printed.
    """
    result = print_config(tmp_path, package, **{variable: raw})

    assert result.returncode == 1, result.stdout
    assert "Traceback" not in result.stderr
    [line] = result.stderr.strip().splitlines()
    shown = variable if sensitive else f"{variable}={raw!r}"
    assert line.startswith(f"Configuration error: {shown} {problem}. ")
    assert sensitive is (raw not in result.stderr + result.stdout)
    assert "Printing configuration values" not in result.stdout


def test_print_config_shows_the_default_for_an_empty_number_setting(tmp_path: Path) -> None:
    result = print_config(
        tmp_path,
        "opal_client",
        OPAL_FETCHING_WORKER_COUNT="",
        OPAL_HTTP_FETCHER_TIMEOUT="",
    )

    assert result.returncode == 0, result.stderr
    assert '"FETCHING_WORKER_COUNT": "6"' in result.stdout
    assert '"HTTP_FETCHER_TIMEOUT": "5' in result.stdout


def test_print_config_refuses_a_keepalive_timeout_option_not_above_0(tmp_path: Path) -> None:
    """The option's value is checked as the environment's is.

    The settings are read before the command line applies its options.
    """
    option = "--statistics-server-keepalive-timeout=0"

    result = print_config(tmp_path, "opal_server", option)

    assert result.returncode == 2, result.stdout
    assert "Traceback" not in result.stderr
    assert "'0' is not a finite number above 0." in result.stderr
    assert "Printing configuration values" not in result.stdout
