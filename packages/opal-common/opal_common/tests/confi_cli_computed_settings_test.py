"""A setting given as a command-line option reaches the settings computed from it.

It does what its environment variable does: the default of another setting that
is computed from it, the format or the passphrase a key is read with, and what
``on_load`` takes from a deprecated setting. A setting that is set itself, by an
option, a variable or code, keeps its value, whatever the order of the options.
"""

import json
from pathlib import Path
from typing import override

import pytest
from click.testing import CliRunner, Result
from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.hazmat.primitives.serialization import (
    BestAvailableEncryption,
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)
from opal_common.authentication.types import EncryptionKeyFormat, PrivateKey
from opal_common.confi import Confi, confi
from opal_common.tests.keyless_start import print_config

KEY = ed25519.Ed25519PrivateKey.generate()
PASSPHRASE = "FAKE-PASSPHRASE-123"
PEM = KEY.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode()
LOCKED_PEM = KEY.private_bytes(
    Encoding.PEM, PrivateFormat.PKCS8, BestAvailableEncryption(PASSPHRASE.encode())
).decode()
SSH = KEY.private_bytes(Encoding.PEM, PrivateFormat.OpenSSH, NoEncryption()).decode()
PUBLIC_PEM = KEY.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo).decode()


class _SampleConfig(Confi):
    BASE_URL = confi.str("BASE_URL", "http://localhost", flags=["-b"])
    API_URL = confi.str("API_URL", confi.delay("{BASE_URL}/api"))
    ITEMS_URL = confi.str("ITEMS_URL", confi.delay(lambda API_URL="": f"{API_URL}/items"))  # noqa: N803  # names the setting it reads
    OTHER = confi.str("OTHER", "other")

    # deprecated: used as PORT when it is set
    OLD_PORT: str | None = confi.str("OLD_PORT", None)
    PORT = confi.int("PORT", 7000)

    KEY_FORMAT = confi.enum("KEY_FORMAT", EncryptionKeyFormat, EncryptionKeyFormat.pem)
    KEY_PASSPHRASE: str | None = confi.str("KEY_PASSPHRASE", None)
    SIGNING_KEY = confi.delay(
        lambda KEY_FORMAT=None, KEY_PASSPHRASE=None: confi.private_key(  # noqa: N803  # names the settings it reads
            "SIGNING_KEY", None, key_format=KEY_FORMAT, passphrase=KEY_PASSPHRASE, sensitive=True
        )
    )

    @override
    def on_load(self) -> None:
        if self.OLD_PORT is not None:
            self.PORT = int(self.OLD_PORT)


def _load(monkeypatch: pytest.MonkeyPatch, **env: str) -> _SampleConfig:
    for name, value in env.items():
        monkeypatch.setenv(f"SAMPLE_{name}", value)
    return _SampleConfig(prefix="SAMPLE_")


def _invoke(config: Confi, *args: str) -> Result:
    return CliRunner().invoke(config.get_cli_object(), list(args), terminal_width=200)


def _apply(config: Confi, *args: str) -> None:
    """Runs the config's command line with ``args``, which it takes."""
    result = _invoke(config, *args)
    assert result.exit_code == 0, result.output


# --- defaults computed from another setting ------------------------------------------


@pytest.mark.parametrize("option", ["--base-url", "-b"])
def test_an_option_reaches_the_defaults_computed_from_it(
    monkeypatch: pytest.MonkeyPatch, option: str
) -> None:
    """ITEMS_URL is computed from API_URL, itself computed from BASE_URL."""
    config = _load(monkeypatch)

    _apply(config, option, "https://example.com")

    assert config.API_URL == "https://example.com/api"
    assert config.ITEMS_URL == "https://example.com/api/items"
    assert json.loads(repr(config))["ITEMS_URL"] == "https://example.com/api/items"


def test_an_option_wins_over_the_variable_for_the_computed_defaults_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _load(monkeypatch, BASE_URL="http://from-the-environment")

    _apply(config, "--base-url", "https://example.com")

    assert config.API_URL == "https://example.com/api"


def test_a_setting_a_variable_sets_keeps_its_value(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _load(monkeypatch, API_URL="http://api")

    _apply(config, "--base-url", "https://example.com")

    assert config.API_URL == "http://api"
    assert config.ITEMS_URL == "http://api/items"


@pytest.mark.parametrize(
    "args",
    [
        ["--base-url", "https://example.com", "--api-url", "http://api"],
        ["--api-url", "http://api", "--base-url", "https://example.com"],
    ],
    ids=["after", "before"],
)
def test_a_setting_an_option_sets_keeps_its_value_in_any_order(
    monkeypatch: pytest.MonkeyPatch, args: list[str]
) -> None:
    config = _load(monkeypatch)

    _apply(config, *args)

    assert config.BASE_URL == "https://example.com"
    assert config.API_URL == "http://api"
    assert config.ITEMS_URL == "http://api/items"


def test_an_option_that_gives_the_computed_default_itself_sets_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _load(monkeypatch)

    _apply(config, "--api-url", config.API_URL, "--base-url", "https://example.com")

    assert config.API_URL == "http://localhost/api"
    assert config.ITEMS_URL == "http://localhost/api/items"


def test_a_setting_code_sets_after_the_load_keeps_its_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _load(monkeypatch)
    config.API_URL = "http://set-by-code"

    _apply(config, "--base-url", "https://example.com")

    assert config.API_URL == "http://set-by-code"


@pytest.mark.parametrize("args", [[], ["--other", "x"]], ids=["no-option", "another-option"])
def test_a_setting_code_changes_does_not_change_the_computed_ones(
    monkeypatch: pytest.MonkeyPatch, args: list[str]
) -> None:
    """Neither at once nor by a command line that does not name it."""
    config = _load(monkeypatch)
    config.BASE_URL = "http://set-by-code"

    assert config.API_URL == "http://localhost/api"
    _apply(config, *args)

    assert config.BASE_URL == "http://set-by-code"
    assert config.API_URL == "http://localhost/api"


def test_the_last_of_two_command_lines_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _load(monkeypatch)

    _apply(config, "--base-url", "https://first.example.com")
    _apply(config, "--base-url", "https://second.example.com")

    assert config.ITEMS_URL == "https://second.example.com/api/items"


def test_an_option_changes_its_own_config_only(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _load(monkeypatch)
    other = _load(monkeypatch, API_URL="http://api")

    _apply(config, "--base-url", "https://example.com")

    assert config.API_URL == "https://example.com/api"
    assert other.BASE_URL == "http://localhost"
    assert json.loads(repr(other))["API_URL"] == "http://api"


# --- what on_load takes from another setting -----------------------------------------


def test_an_option_reaches_what_on_load_takes_from_it(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _load(monkeypatch)

    _apply(config, "--old-port", "8000")

    assert config.PORT == 8000


@pytest.mark.parametrize(
    "args",
    [
        ["--old-port", "8000", "--port", "9000"],
        ["--port", "9000", "--old-port", "8000"],
    ],
)
def test_an_option_wins_over_what_on_load_takes_from_another(
    monkeypatch: pytest.MonkeyPatch, args: list[str]
) -> None:
    config = _load(monkeypatch)

    _apply(config, *args)

    assert config.PORT == 9000


def test_an_option_wins_over_what_on_load_takes_from_a_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _load(monkeypatch, OLD_PORT="8000")

    _apply(config, "--port", "9000")

    assert config.PORT == 9000


# --- keys, read with the format and the passphrase of other settings -----------------


@pytest.mark.parametrize(
    ("key", "read_with"),
    [
        (SSH, ["--key-format", "ssh"]),
        (LOCKED_PEM, ["--key-passphrase", PASSPHRASE]),
    ],
    ids=["format", "passphrase"],
)
@pytest.mark.parametrize("key_first", [True, False])
def test_a_key_option_is_read_with_the_options_it_needs_in_any_order(
    monkeypatch: pytest.MonkeyPatch, key: str, read_with: list[str], *, key_first: bool
) -> None:
    config = _load(monkeypatch)
    key_option = ["--signing-key", key]

    _apply(config, *(key_option + read_with if key_first else read_with + key_option))

    assert isinstance(config.SIGNING_KEY, PrivateKey)
    assert config.SIGNING_KEY.public_key() == KEY.public_key()


def test_a_key_option_is_read_with_the_format_a_variable_sets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _load(monkeypatch, KEY_FORMAT="ssh")

    _apply(config, "--signing-key", SSH)

    assert isinstance(config.SIGNING_KEY, PrivateKey)


def test_a_key_a_variable_sets_is_refused_in_the_format_an_option_gives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As it is when the format is a variable too: in one line, without the key."""
    config = _load(monkeypatch, SIGNING_KEY=PEM)

    result = _invoke(config, "--key-format", "ssh")

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    message = str(result.exception)
    assert message.startswith(
        "Configuration error: SAMPLE_SIGNING_KEY is not a private key in the ssh format. "
    )
    assert "\n" not in message
    assert PEM.splitlines()[1] not in result.output


def test_a_key_code_sets_after_the_load_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _load(monkeypatch, SIGNING_KEY=PEM)
    config.SIGNING_KEY = None

    _apply(config, "--key-format", "ssh")

    assert config.SIGNING_KEY is None


def test_a_wrong_key_option_is_refused_without_showing_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _load(monkeypatch)

    result = _invoke(config, "--signing-key", PEM, "--key-format", "ssh")

    assert result.exit_code == 2, result.output
    assert (
        "Invalid value for '--signing-key': is not a private key in the ssh format. Set it to "
        in " ".join(result.output.split())
    )
    assert PEM.splitlines()[1] not in result.output
    assert config.SIGNING_KEY is None


# --- OPAL's own command lines ---------------------------------------------------------

_CONN_RETRY = '{"wait_strategy": "fixed", "wait_time": 3, "attempts": 4}'


@pytest.mark.parametrize(
    ("package", "name", "value", "computed"),
    [
        (
            "opal_client",
            "SERVER_URL",
            "https://opal.example.com",
            {
                "SERVER_WS_URL": "wss://opal.example.com",
                "SERVER_PUBSUB_URL": "wss://opal.example.com/ws",
                "DEFAULT_DATA_SOURCES_CONFIG_URL": "https://opal.example.com/data/config",
            },
        ),
        (
            "opal_client",
            "SERVER_WS_URL",
            "wss://ws.example.com",
            {"SERVER_PUBSUB_URL": "wss://ws.example.com/ws"},
        ),
        (
            "opal_client",
            "DATA_STORE_CONN_RETRY",
            _CONN_RETRY,
            {"DATA_UPDATER_CONN_RETRY": "attempts=4"},
        ),
        ("opal_client", "LOG_FORMAT_INCLUDE_PID", "true", {"LOG_FORMAT": "{process}"}),
        (
            "opal_server",
            "ALL_DATA_ROUTE",
            "/all",
            {
                "ALL_DATA_URL": "http://localhost:7002/all",
                "DATA_CONFIG_SOURCES": "url='http://localhost:7002/all'",
            },
        ),
        (
            "opal_server",
            "ALL_DATA_URL",
            "https://data.example.com",
            {"DATA_CONFIG_SOURCES": "url='https://data.example.com'"},
        ),
        (
            "opal_server",
            "ALL_DATA_TOPIC",
            "everything",
            {"DATA_CONFIG_SOURCES": "topics=['everything']"},
        ),
        ("opal_server", "SERVER_PORT", "8123", {"SERVER_BIND_PORT": "8123"}),
        ("opal_server", "LOG_FORMAT_INCLUDE_PID", "true", {"LOG_FORMAT": "{process}"}),
    ],
)
def test_print_config_shows_the_same_for_the_option_and_the_variable(
    tmp_path: Path, package: str, name: str, value: str, computed: dict[str, str]
) -> None:
    option = "--" + name.lower().replace("_", "-")

    from_option = print_config(tmp_path, package, option, value)
    from_variable = print_config(tmp_path, package, **{f"OPAL_{name}": value})

    assert from_option.returncode == 0, from_option.stderr
    assert from_option.stdout == from_variable.stdout
    for setting, shown in computed.items():
        (line,) = [
            line for line in from_option.stdout.splitlines() if line.startswith(f'  "{setting}": ')
        ]
        assert shown in line


@pytest.mark.parametrize(
    ("name", "args"),
    [
        (
            "AUTH_PRIVATE_KEY",
            ["--auth-private-key", LOCKED_PEM, "--auth-private-key-passphrase", PASSPHRASE],
        ),
        ("AUTH_PRIVATE_KEY", ["--auth-private-key", SSH, "--auth-private-key-format", "ssh"]),
        ("AUTH_PUBLIC_KEY", ["--auth-public-key", PUBLIC_PEM, "--auth-public-key-format", "pem"]),
    ],
    ids=["passphrase", "private-format", "public-format"],
)
def test_the_server_reads_a_key_option_with_the_options_after_it(
    tmp_path: Path, name: str, args: list[str]
) -> None:
    result = print_config(tmp_path, "opal_server", *args)

    assert result.returncode == 0, result.stderr
    assert f'"{name}": "<' in result.stdout
    assert PASSPHRASE not in result.stdout
