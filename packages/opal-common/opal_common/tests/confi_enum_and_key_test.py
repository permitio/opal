"""A wrong value in an enum, key or JSON setting ends the process with one line naming the setting.

The line says what the setting takes. It shows the value of an enum setting,
but never that of a key or of a JSON setting, which can hold a credential.
OPAL_CONFIG_FILE_DIR, which names the folder the other settings may be read
from, ends the process the same way.
"""

import json
import logging
import os
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from click.testing import CliRunner
from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.hazmat.primitives.serialization import (
    BestAvailableEncryption,
    Encoding,
    KeySerializationEncryption,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)
from opal_common.authentication.types import EncryptionKeyFormat
from opal_common.confi import Confi, confi
from opal_common.start_refusal import START_REFUSED_EXIT_CODE
from opal_common.tests.keyless_start import REPO_ROOT, free_port, keyless_env, run

FAKE_KEY = "FAKE-KEY-123"
KEY = ed25519.Ed25519PrivateKey.generate()


class _SampleConfig(Confi):
    FORMAT = confi.enum("FORMAT", EncryptionKeyFormat, EncryptionKeyFormat.ssh)
    PRIVATE_KEY_FORMAT = confi.enum(
        "PRIVATE_KEY_FORMAT", EncryptionKeyFormat, EncryptionKeyFormat.pem
    )
    PUBLIC_KEY = confi.public_key("PUBLIC_KEY", None, key_format=EncryptionKeyFormat.ssh)
    PEM_PRIVATE_KEY = confi.private_key("PEM_PRIVATE_KEY", None, key_format=EncryptionKeyFormat.pem)
    LOCKED_PRIVATE_KEY = confi.private_key(
        "LOCKED_PRIVATE_KEY", None, key_format=EncryptionKeyFormat.pem, passphrase="right"
    )


def _load(monkeypatch: pytest.MonkeyPatch, name: str, value: str) -> _SampleConfig:
    monkeypatch.setenv(f"SAMPLE_{name}", value)
    return _SampleConfig(prefix="SAMPLE_")


def _load_error(monkeypatch: pytest.MonkeyPatch, name: str, value: str) -> str:
    """The message of the error that ends the process on loading the setting."""
    with pytest.raises(SystemExit) as stopped:
        _load(monkeypatch, name, value)
    return str(stopped.value)


def _private_pem(encryption: KeySerializationEncryption | None = None) -> str:
    return KEY.private_bytes(
        Encoding.PEM, PrivateFormat.PKCS8, encryption or NoEncryption()
    ).decode()


def _public_ssh() -> str:
    return KEY.public_key().public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH).decode()


# --- enum settings -----------------------------------------------------------------


def test_an_enum_setting_reads_a_member_s_value(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _load(monkeypatch, "FORMAT", "der").FORMAT is EncryptionKeyFormat.der


@pytest.mark.parametrize("raw", ["pemm", "PEM", "", " pem"])
def test_another_enum_value_ends_the_process_naming_the_accepted_values(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    assert _load_error(monkeypatch, "FORMAT", raw) == (
        f"Configuration error: SAMPLE_FORMAT={raw!r} is not one of pem, ssh, der. "
        "Set it to one of them, written as here, or leave it unset for the setting's default."
    )


def test_a_sensitive_enum_setting_s_value_is_not_shown(monkeypatch: pytest.MonkeyPatch) -> None:
    message = _load_error(monkeypatch, "PRIVATE_KEY_FORMAT", FAKE_KEY)

    assert message.startswith("Configuration error: SAMPLE_PRIVATE_KEY_FORMAT is not one of pem, ")
    assert FAKE_KEY not in message


# --- key settings ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "key"),
    [
        pytest.param("PUBLIC_KEY", lambda: FAKE_KEY, id="public garbage"),
        pytest.param("PUBLIC_KEY", lambda: "", id="public empty"),
        pytest.param("PUBLIC_KEY", lambda: f"ssh-{FAKE_KEY} AAAA", id="public unknown type"),
        pytest.param("PUBLIC_KEY", _private_pem, id="private key as the public one"),
        pytest.param("PEM_PRIVATE_KEY", lambda: FAKE_KEY, id="private garbage"),
        pytest.param("PEM_PRIVATE_KEY", _public_ssh, id="public key as the private one"),
        pytest.param(
            "PEM_PRIVATE_KEY",
            lambda: _private_pem(BestAvailableEncryption(b"right")),
            id="passphrase missing",
        ),
        pytest.param(
            "LOCKED_PRIVATE_KEY",
            lambda: _private_pem(BestAvailableEncryption(b"other")),
            id="passphrase wrong",
        ),
        pytest.param("LOCKED_PRIVATE_KEY", _private_pem, id="passphrase not needed"),
    ],
)
def test_a_wrong_key_ends_the_process_without_showing_it(
    monkeypatch: pytest.MonkeyPatch, name: str, key: Callable[[], str]
) -> None:
    raw = key()

    message = _load_error(monkeypatch, name, raw)

    kind, key_format = ("public", "ssh") if name == "PUBLIC_KEY" else ("private", "pem")
    assert message.startswith(
        f"Configuration error: SAMPLE_{name} is not a {kind} key in the {key_format} format. "
    )
    assert "\n" not in message
    assert FAKE_KEY not in message
    assert not [line for line in raw.splitlines() if line in message]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_a_key_file_that_cannot_be_read_ends_the_process_without_its_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    key_file = tmp_path / "key.pub"
    key_file.write_text(_public_ssh())
    key_file.chmod(0)

    message = _load_error(monkeypatch, "PUBLIC_KEY", str(key_file))

    assert message.startswith("Configuration error: SAMPLE_PUBLIC_KEY names a file")
    assert "Permission denied" in message
    assert str(key_file) not in message


@pytest.mark.parametrize("kind", ["public_key", "private_key"])
def test_a_wrong_key_read_at_once_is_not_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, kind: str
) -> None:
    """With ``is_model=False`` the builder itself reads the key."""
    monkeypatch.setenv("SAMPLE_KEY", FAKE_KEY)
    eager = Confi(prefix="SAMPLE_", is_model=False)

    with (
        caplog.at_level(logging.DEBUG),
        pytest.raises(SystemExit, match="SAMPLE_KEY is not a"),
    ):
        getattr(eager, kind)("KEY", key_format=EncryptionKeyFormat.ssh)

    assert FAKE_KEY not in caplog.text


@pytest.mark.parametrize("option", ["--public-key", "--pem-private-key"])
def test_a_wrong_key_option_is_refused_without_showing_it(option: str) -> None:
    cli = _SampleConfig(prefix="SAMPLE_").get_cli_object()

    result = CliRunner().invoke(cli, [option, FAKE_KEY], terminal_width=200)

    assert result.exit_code == 2, result.output
    assert f"Invalid value for '{option}'" in result.output
    assert FAKE_KEY not in result.output


# --- OPAL's own settings, in a new interpreter --------------------------------------

_NOT_A_PUBLIC_KEY = "is not a public key in the ssh format"
_NOT_A_PRIVATE_KEY = "is not a private key in the pem format"
_KEY_FORMATS = "is not one of pem, ssh, der"
#: ``topics`` is a list in the settings model, and the entry holds credentials.
_BROKEN_DATA_SOURCES = json.dumps(
    {
        "config": {
            "entries": [
                {
                    "url": f"https://user:{FAKE_KEY}@data.example.test/all?token={FAKE_KEY}",
                    "topics": 5,
                    "config": {"headers": {"Authorization": f"Bearer {FAKE_KEY}"}},
                }
            ]
        }
    }
)

_PUBLIC_KEY = pytest.param(
    "opal_server", "OPAL_AUTH_PUBLIC_KEY", FAKE_KEY, _NOT_A_PUBLIC_KEY, id="public key"
)
_PRIVATE_KEY = pytest.param(
    "opal_server", "OPAL_AUTH_PRIVATE_KEY", FAKE_KEY, _NOT_A_PRIVATE_KEY, id="private key"
)
_DATA_SOURCES = pytest.param(
    "opal_server",
    "OPAL_DATA_CONFIG_SOURCES",
    _BROKEN_DATA_SOURCES,
    "does not fit its settings model: ",
    id="data sources",
)
_POLICY_SOURCE = pytest.param(
    "opal_server", "OPAL_POLICY_SOURCE_TYPE", "GITT", "is not one of GIT, API", id="policy source"
)
_POLICY_STORE = pytest.param(
    "opal_client", "OPAL_POLICY_STORE_TYPE", "opa", "is not one of OPA, CEDAR", id="policy store"
)
_SETTINGS_FOLDER = pytest.param(
    "opal_server",
    "OPAL_CONFIG_FILE_DIR",
    "/no/such/folder",
    "is not a folder",
    id="settings folder",
)


def _environment(variable: str, raw: str) -> dict[str, str]:
    return keyless_env(**{"OPAL_AUTH_DISABLED": "true", variable: raw})


def _assert_refused_once_in_one_line(
    result: subprocess.CompletedProcess[str], variable: str, raw: str, problem: str
) -> None:
    """The process wrote the refusal as its only line, without a credential in it."""
    [line] = result.stderr.strip().splitlines()
    hidden = "PRIVATE_KEY" in variable or FAKE_KEY in raw
    shown = variable if hidden else f"{variable}={raw!r}"
    assert line.startswith(f"Configuration error: {shown} {problem}"), result.stderr
    assert FAKE_KEY not in result.stderr + result.stdout


@pytest.mark.parametrize(
    ("package", "variable", "raw", "problem"),
    [
        _PUBLIC_KEY,
        _PRIVATE_KEY,
        _DATA_SOURCES,
        _POLICY_SOURCE,
        _POLICY_STORE,
        _SETTINGS_FOLDER,
        ("opal_client", "OPAL_CONFIG_FILE_DIR", "/no/such/folder", "is not a folder"),
        ("opal_client", "OPAL_AUTH_PUBLIC_KEY", FAKE_KEY, _NOT_A_PUBLIC_KEY),
        ("opal_server", "OPAL_AUTH_PUBLIC_KEY_FORMAT", "SSH", _KEY_FORMATS),
        ("opal_server", "OPAL_AUTH_PRIVATE_KEY_FORMAT", "PEM", _KEY_FORMATS),
        ("opal_server", "OPAL_AUTH_JWT_ALGORITHM", "RS257", "is not one of "),
        ("opal_server", "OPAL_POLICY_BUNDLE_SERVER_TYPE", "S3", "is not one of HTTP, AWS-S3"),
        ("opal_client", "OPAL_POLICY_STORE_AUTH_TYPE", "basic", "is not one of none, token, oauth"),
        ("opal_client", "OPAL_INLINE_OPA_LOG_FORMAT", "json", "is not one of none, minimal, "),
        ("opal_client", "OPAL_INLINE_CEDAR_LOG_FORMAT", "json", "is not one of none, minimal, "),
    ],
)
def test_importing_the_app_ends_with_the_refusal_s_exit_code(
    package: str, variable: str, raw: str, problem: str, tmp_path: Path
) -> None:
    """Uvicorn and gunicorn start a worker again that ends with another code.

    Mutations: with the settings' own ValueError, configuring the log for it
    reads the broken setting again, and the import ends in two Tracebacks;
    with the settings' folder looked up when opal_common.confi is imported,
    a wrong one ends the import with status 1.
    """
    result = run(["-c", f"import {package}.main"], _environment(variable, raw), tmp_path)

    assert result.returncode == START_REFUSED_EXIT_CODE, result.stderr
    _assert_refused_once_in_one_line(result, variable, raw, problem)


@pytest.mark.parametrize(
    ("package", "variable", "raw", "problem"),
    [_PUBLIC_KEY, _PRIVATE_KEY, _DATA_SOURCES, _POLICY_SOURCE, _POLICY_STORE, _SETTINGS_FOLDER],
)
def test_the_run_command_ends_with_the_one_line_error(
    package: str, variable: str, raw: str, problem: str, tmp_path: Path
) -> None:
    """``opal-server run`` or ``opal-client run``, as for a number or a boolean setting."""
    command = ["-c", f"from {package}.cli import cli; cli()", "run"]

    result = run(command, _environment(variable, raw), tmp_path)

    assert result.returncode == 1, result.stderr
    _assert_refused_once_in_one_line(result, variable, raw, problem)


@pytest.mark.parametrize(
    ("package", "variable", "raw", "problem"),
    [_PUBLIC_KEY, _DATA_SOURCES, _POLICY_SOURCE, _POLICY_STORE, _SETTINGS_FOLDER],
)
def test_uvicorn_with_two_workers_stops_instead_of_starting_them_again(
    package: str, variable: str, raw: str, problem: str, tmp_path: Path
) -> None:
    """Mutation: with exit status 1 from the workers, the run times out."""
    engine = ["-m", "uvicorn", f"{package}.main:app", "--workers", "2"]

    result = run([*engine, "--port", str(free_port())], _environment(variable, raw), tmp_path)

    assert 1 <= result.stderr.count(variable) <= 2, result.stderr
    assert problem in result.stderr
    assert "failed to start, stopping the parent process" in result.stderr
    assert "Traceback" not in result.stderr
    assert FAKE_KEY not in result.stderr + result.stdout


@pytest.mark.parametrize(
    ("package", "variable", "raw", "problem"),
    [_PUBLIC_KEY, _PRIVATE_KEY, _POLICY_SOURCE, _POLICY_STORE, _SETTINGS_FOLDER],
)
def test_gunicorn_s_master_stops_before_any_worker(
    package: str, variable: str, raw: str, problem: str, tmp_path: Path
) -> None:
    """The images' start: ``scripts/gunicorn_conf.py`` reads the settings in the master."""
    engine = ["-m", "gunicorn", "-k", "uvicorn_worker.UvicornWorker", "--workers", "2"]
    conf = ["-c", str(REPO_ROOT / "scripts" / "gunicorn_conf.py")]
    bind = ["-b", f"127.0.0.1:{free_port()}", f"{package}.main:app"]

    result = run([*engine, *conf, *bind], _environment(variable, raw), tmp_path)

    assert result.returncode == 1, result.stderr
    assert result.stderr.count(variable) == 1, result.stderr
    assert problem in result.stderr
    assert "Booting worker" not in result.stderr
    assert "Traceback" not in result.stderr
    assert FAKE_KEY not in result.stderr + result.stdout
