"""A list setting takes its items comma-separated (or split on the setting's
own delimiter), or as a JSON array of strings.

A value that starts with "[" is read as JSON. One that is not a JSON array
of strings ends the process with an error that names the setting's
environment variable, and the value unless the setting is sensitive, rather
than being split into items such as "[a" and "b]". A list of hosts may still
start with an IPv6 address in brackets, read comma-separated.
"""

import json
import logging
import os
import subprocess
import sys

import pytest
from opal_common.confi import Confi, confi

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


def _load(monkeypatch, **env: str) -> _ListsConfig:
    for key, value in env.items():
        monkeypatch.setenv(f"SAMPLE_{key}", value)
    return _ListsConfig(prefix="SAMPLE_")


def _load_error(monkeypatch, **env: str) -> str:
    """The message of the error that ends the process on loading env."""
    with pytest.raises(SystemExit) as stopped:
        _load(monkeypatch, **env)
    return str(stopped.value)


def _warnings(caplog):
    return [r for r in caplog.records if r.levelno >= logging.WARNING]


def _environment_without_settings_folder() -> dict:
    """This process's environment, without a folder of settings files that
    the CLI under test would read."""
    return {k: v for k, v in os.environ.items() if k != "OPAL_CONFIG_FILE_DIR"}


@pytest.mark.parametrize(
    "raw, expected",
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
    monkeypatch, caplog, raw, expected
):
    config = _load(monkeypatch, ITEMS=raw)

    assert config.ITEMS == expected
    assert _warnings(caplog) == []


@pytest.mark.parametrize(
    "raw, expected",
    [("a,b", ["a", "b"]), (" a , b ", ["a", "b"]), ("a", ["a"]), ("", [])],
    ids=["two", "padded", "one", "empty"],
)
def test_comma_separated_items_are_read_as_before(monkeypatch, raw, expected):
    assert _load(monkeypatch, ITEMS=raw).ITEMS == expected


@pytest.mark.parametrize(
    "raw, expected",
    [("'a,b',c", ["a,b", "c"]), ("a\\\\b,c", ["a\\b", "c"]), ("a,b # c,d", ["a", "b"])],
    ids=["quotes-removed", "backslash-escapes", "hash-starts-a-comment"],
)
def test_separated_items_are_read_like_shell_words(monkeypatch, raw, expected):
    assert _load(monkeypatch, ITEMS=raw).ITEMS == expected


@pytest.mark.parametrize(
    "name, raw",
    [
        ("ITEMS", "data.example.com,o'brien.example.com"),
        ("ITEMS", '"a,b'),
        ("ITEMS", "a,b\\"),
        ("ITEMS", "[::1],'x"),
        ("DIRS", "a:'b"),
    ],
)
def test_separated_items_that_do_not_split_end_the_process(monkeypatch, name, raw):
    message = _load_error(monkeypatch, **{name: raw})

    assert message.startswith(
        f"Configuration error: SAMPLE_{name}={raw!r} has a quote that is not closed "
        "or ends in a backslash. "
    )
    assert "JSON array of strings" in message
    assert "\n" not in message


def test_the_split_error_leaves_out_a_sensitive_setting_s_value(monkeypatch, caplog):
    message = _load_error(monkeypatch, SECRET_ITEMS=f"a,{FAKE_KEY}'")

    assert message.startswith("Configuration error: SAMPLE_SECRET_ITEMS has a quote")
    assert FAKE_KEY not in message
    assert FAKE_KEY not in caplog.text


def test_a_list_with_its_own_delimiter_takes_a_json_array_too(monkeypatch):
    assert _load(monkeypatch, DIRS="a/b:c").DIRS == ["a/b", "c"]
    assert _load(monkeypatch, DIRS='["a/b", "c:d"]').DIRS == ["a/b", "c:d"]


def test_a_setting_that_is_not_set_keeps_its_default(monkeypatch):
    monkeypatch.delenv("SAMPLE_ITEMS", raising=False)

    assert _load(monkeypatch).ITEMS == ["default"]


@pytest.mark.parametrize("raw", NOT_JSON_ARRAYS_OF_STRINGS)
def test_a_value_starting_with_a_bracket_that_is_no_json_array_of_strings_ends_the_process(
    monkeypatch, raw
):
    message = _load_error(monkeypatch, ITEMS=raw)

    assert f"SAMPLE_ITEMS={raw!r}" in message
    assert "JSON array of strings" in message
    assert "comma-separated" in message
    assert "\n" not in message


def test_the_error_names_the_setting_s_own_delimiter(monkeypatch):
    message = _load_error(monkeypatch, DIRS="[a:b]")

    assert "SAMPLE_DIRS" in message
    assert "separated by ':'" in message


@pytest.mark.parametrize("name", ["SECRET_ITEMS", "FLAGGED_SENSITIVE"])
def test_the_error_leaves_out_a_sensitive_setting_s_value(monkeypatch, caplog, name):
    message = _load_error(monkeypatch, **{name: f"['{FAKE_KEY}']"})

    assert f"SAMPLE_{name}" in message
    assert "JSON array of strings" in message
    assert FAKE_KEY not in message
    assert FAKE_KEY not in caplog.text


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("[::1]", ["[::1]"]),
        ("[::1],example.com", ["[::1]", "example.com"]),
        ("[0:0::1], [fe80::1%eth0]:8080", ["[0:0::1]", "[fe80::1%eth0]:8080"]),
        ("[::ffff:10.0.0.1],10.0.0.2", ["[::ffff:10.0.0.1]", "10.0.0.2"]),
    ],
    ids=["one", "with-a-name", "two-with-zone-and-port", "ipv4-mapped"],
)
def test_a_host_list_may_start_with_an_ipv6_address_in_brackets(
    monkeypatch, caplog, raw, expected
):
    assert _load(monkeypatch, ITEMS=raw).ITEMS == expected
    assert _warnings(caplog) == []


def test_an_eagerly_read_setting_follows_the_same_rules(monkeypatch):
    """With ``is_model=False`` the builders return the value directly."""
    monkeypatch.setenv("SAMPLE_EAGER_JSON", '["a", "b"]')
    monkeypatch.setenv("SAMPLE_EAGER_WRONG", "[a, b]")
    eager = Confi(prefix="SAMPLE_", is_model=False)

    assert eager.list("EAGER_JSON", []) == ["a", "b"]
    with pytest.raises(SystemExit, match=r"SAMPLE_EAGER_WRONG='\[a, b\]'"):
        eager.list("EAGER_WRONG", [])


# --- a list setting that matters: the client's data topics -----------------------


@pytest.mark.parametrize(
    "raw",
    ["policy_data,tenant_1", " policy_data , tenant_1 ", '["policy_data", "tenant_1"]'],
    ids=["comma-separated", "comma-separated-padded", "json-array"],
)
def test_data_topics_are_the_same_in_either_form(monkeypatch, raw):
    client_config = pytest.importorskip("opal_client.config")
    monkeypatch.setenv("OPAL_DATA_TOPICS", raw)

    loaded = client_config.OpalClientConfig(prefix="OPAL_")

    assert loaded.DATA_TOPICS == ["policy_data", "tenant_1"]


def test_print_config_exits_with_the_one_line_error_for_data_topics(tmp_path):
    pytest.importorskip("opal_client.cli")
    raw = "['policy_data', 'tenant_1']"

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
        env={**_environment_without_settings_folder(), "OPAL_DATA_TOPICS": raw},
    )

    assert result.returncode != 0, result.stdout
    assert "Traceback" not in result.stderr
    [line] = result.stderr.strip().splitlines()
    assert f"OPAL_DATA_TOPICS={raw!r}" in line
    assert "not a JSON array of strings" in line
    assert "Printing configuration values" not in result.stdout


def test_data_topics_written_as_json_print_as_their_items(tmp_path):
    pytest.importorskip("opal_client.cli")
    topics = ["policy_data", "tenant_1"]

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
        env={
            **_environment_without_settings_folder(),
            "OPAL_DATA_TOPICS": json.dumps(topics),
        },
    )

    assert result.returncode == 0, result.stderr
    assert f'"DATA_TOPICS": "{topics!r}"' in result.stdout
