"""A list setting takes its items comma-separated, or as a JSON array of strings.

Comma-separated means split on the setting's own delimiter, when it has one.

A value that starts with "[" is read as JSON. One that is not a JSON array
of strings ends the process with an error that names the setting's
environment variable, and the value unless the setting is sensitive, rather
than being split into items such as "[a" and "b]". A list of hosts may still
start with an IPv6 address in brackets, read comma-separated.
"""

import json
import logging
from pathlib import Path

import pytest
from click.testing import CliRunner, Result
from opal_common.confi import Confi, confi
from opal_common.tests.keyless_start import print_config

FAKE_KEY = "FAKE-KEY-123"
NOT_JSON_ARRAYS_OF_STRINGS = [
    '["a", "b"',
    "['a', 'b']",
    "[a, b]",
    "[a,b]",
    "[a]",
    "[policy_data]",
    "[1, 2]",
    '["a", 1]',
    '[["a"]]',
    "[null]",
    '["a"] trailing',
    "[a-z]*.rego",
    "[::1",
    "[::1],[a]",
    "[::1],b]",
    "[not-an-ip]",
    "[::1]x",
]


class _ListsConfig(Confi):
    ITEMS = confi.list("ITEMS", ["default"])
    DIRS = confi.list("DIRS", ["."], delimiter=":")
    # sensitive by its name
    SECRET_ITEMS = confi.list("SECRET_ITEMS", [])
    FLAGGED_SENSITIVE = confi.list("FLAGGED_SENSITIVE", [], sensitive=True)


def _load(monkeypatch: pytest.MonkeyPatch, **env: str) -> _ListsConfig:
    for key, value in env.items():
        monkeypatch.setenv(f"SAMPLE_{key}", value)
    return _ListsConfig(prefix="SAMPLE_")


def _load_error(monkeypatch: pytest.MonkeyPatch, **env: str) -> str:
    """The message of the error that ends the process on loading env."""
    with pytest.raises(SystemExit) as stopped:
        _load(monkeypatch, **env)
    return str(stopped.value)


def _warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('["a", "b"]', ["a", "b"]),
        ('["a","b"]', ["a", "b"]),
        ('  [ "a" , "b" ]  ', ["a", "b"]),
        ('[" a ", "b"]', ["a", "b"]),
        ("[]", []),
        ('["a, b", "c"]', ["a, b", "c"]),
        ('["#x", "q\\"uote", "back\\\\slash"]', ["#x", 'q"uote', "back\\slash"]),
    ],
    ids=[
        "spaced",
        "compact",
        "padded",
        "items-stripped-as-comma-items-are",
        "empty",
        "comma-in-an-item",
        "read-as-written-not-as-shell-words",
    ],
)
def test_a_json_array_of_strings_is_read_as_its_items(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    raw: str,
    expected: list[str],
) -> None:
    config = _load(monkeypatch, ITEMS=raw)

    assert expected == config.ITEMS
    assert _warnings(caplog) == []


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("a,b", ["a", "b"]), (" a , b ", ["a", "b"]), ("a", ["a"]), ("", [])],
    ids=["two", "padded", "one", "empty"],
)
def test_comma_separated_items_are_read_as_before(
    monkeypatch: pytest.MonkeyPatch, raw: str, expected: list[str]
) -> None:
    assert expected == _load(monkeypatch, ITEMS=raw).ITEMS


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("'a,b',c", ["a,b", "c"]), ("a\\\\b,c", ["a\\b", "c"]), ("a,b # c,d", ["a", "b"])],
    ids=["quotes-removed", "backslash-escapes", "hash-starts-a-comment"],
)
def test_separated_items_are_read_like_shell_words(
    monkeypatch: pytest.MonkeyPatch, raw: str, expected: list[str]
) -> None:
    assert expected == _load(monkeypatch, ITEMS=raw).ITEMS


@pytest.mark.parametrize(
    ("name", "raw"),
    [
        ("ITEMS", "data.example.com,o'brien.example.com"),
        ("ITEMS", '"a,b'),
        ("ITEMS", "a,b\\"),
        ("ITEMS", "[::1],'x"),
        ("DIRS", "a:'b"),
    ],
)
def test_separated_items_that_do_not_split_end_the_process(
    monkeypatch: pytest.MonkeyPatch, name: str, raw: str
) -> None:
    message = _load_error(monkeypatch, **{name: raw})

    assert message.startswith(
        f"Configuration error: SAMPLE_{name}={raw!r} has a quote that is not closed "
        "or ends in a backslash. "
    )
    assert "JSON array of strings" in message
    assert "\n" not in message


def test_the_split_error_leaves_out_a_sensitive_setting_s_value(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    message = _load_error(monkeypatch, SECRET_ITEMS=f"a,{FAKE_KEY}'")

    assert message.startswith("Configuration error: SAMPLE_SECRET_ITEMS has a quote")
    assert FAKE_KEY not in message
    assert FAKE_KEY not in caplog.text


def test_a_list_with_its_own_delimiter_takes_a_json_array_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _load(monkeypatch, DIRS="a/b:c").DIRS == ["a/b", "c"]
    assert _load(monkeypatch, DIRS='["a/b", "c:d"]').DIRS == ["a/b", "c:d"]


def test_a_setting_that_is_not_set_keeps_its_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SAMPLE_ITEMS", raising=False)

    assert _load(monkeypatch).ITEMS == ["default"]


@pytest.mark.parametrize("raw", NOT_JSON_ARRAYS_OF_STRINGS)
def test_a_value_starting_with_a_bracket_that_is_no_json_array_of_strings_ends_the_process(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    message = _load_error(monkeypatch, ITEMS=raw)

    assert f"SAMPLE_ITEMS={raw!r}" in message
    assert "JSON array of strings" in message
    assert "comma-separated" in message
    assert "\n" not in message


def test_the_error_names_the_setting_s_own_delimiter(monkeypatch: pytest.MonkeyPatch) -> None:
    message = _load_error(monkeypatch, DIRS="[a:b]")

    assert "SAMPLE_DIRS" in message
    assert "separated by ':'" in message


@pytest.mark.parametrize("name", ["SECRET_ITEMS", "FLAGGED_SENSITIVE"])
def test_the_error_leaves_out_a_sensitive_setting_s_value(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    message = _load_error(monkeypatch, **{name: f"['{FAKE_KEY}']"})

    assert f"SAMPLE_{name}" in message
    assert "JSON array of strings" in message
    assert FAKE_KEY not in message
    assert FAKE_KEY not in caplog.text


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("[::1]", ["[::1]"]),
        ("[::1],example.com", ["[::1]", "example.com"]),
        ("[0:0::1], [fe80::1%eth0]:8080", ["[0:0::1]", "[fe80::1%eth0]:8080"]),
        ("[::ffff:10.0.0.1],10.0.0.2", ["[::ffff:10.0.0.1]", "10.0.0.2"]),
    ],
    ids=["one", "with-a-name", "two-with-zone-and-port", "ipv4-mapped"],
)
def test_a_host_list_may_start_with_an_ipv6_address_in_brackets(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, raw: str, expected: list[str]
) -> None:
    assert expected == _load(monkeypatch, ITEMS=raw).ITEMS
    assert _warnings(caplog) == []


# --- the command-line option ------------------------------------------------------


def _invoke(config: _ListsConfig, *args: str) -> Result:
    return CliRunner().invoke(config.get_cli_object(), list(args), terminal_width=200)


@pytest.mark.parametrize(
    ("name", "raw"),
    [("ITEMS", "a, b"), ("ITEMS", '["a", "b"]'), ("ITEMS", ""), ("DIRS", "a/b:c")],
)
def test_the_option_takes_what_the_variable_takes(
    monkeypatch: pytest.MonkeyPatch, name: str, raw: str
) -> None:
    config = _load(monkeypatch)

    result = _invoke(config, f"--{name.lower()}", raw)

    assert result.exit_code == 0, result.output
    assert getattr(config, name) == getattr(_load(monkeypatch, **{name: raw}), name)


def test_a_list_without_an_option_keeps_its_items(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _load(monkeypatch, ITEMS="a,b")

    result = _invoke(config, "--dirs", "c")

    assert result.exit_code == 0, result.output
    assert config.ITEMS == ["a", "b"]


def test_an_option_that_is_no_list_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _invoke(_load(monkeypatch), "--items", "[a]")

    assert result.exit_code == 2, result.output
    assert "Invalid value for '--items'" in result.output
    assert "JSON array of strings" in result.output


def test_a_refused_option_leaves_out_a_sensitive_setting_s_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _invoke(_load(monkeypatch), "--secret-items", f"['{FAKE_KEY}']")

    assert result.exit_code == 2, result.output
    assert FAKE_KEY not in result.output


# --- a list setting that matters: the client's data topics -----------------------


@pytest.mark.parametrize(
    "raw",
    ["policy_data,tenant_1", " policy_data , tenant_1 ", '["policy_data", "tenant_1"]'],
    ids=["comma-separated", "comma-separated-padded", "json-array"],
)
def test_data_topics_are_the_same_in_either_form(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    client_config = pytest.importorskip("opal_client.config")
    monkeypatch.setenv("OPAL_DATA_TOPICS", raw)

    loaded = client_config.OpalClientConfig(prefix="OPAL_")

    assert loaded.DATA_TOPICS == ["policy_data", "tenant_1"]


def test_data_topics_written_as_json_print_as_their_items(tmp_path: Path) -> None:
    topics = ["policy_data", "tenant_1"]

    result = print_config(tmp_path, "opal_client", OPAL_DATA_TOPICS=json.dumps(topics))

    assert result.returncode == 0, result.stderr
    assert f'"DATA_TOPICS": "{topics!r}"' in result.stdout
