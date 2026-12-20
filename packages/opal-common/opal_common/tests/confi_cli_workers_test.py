"""A process that the command starts afresh reads the command line's options too.

uvicorn starts each of several workers as a new process, which reads its settings
from the environment. ``export_options`` puts the options there, each under the
name of its variable. (``opal-server run`` and ``opal-client run`` with two real
workers: auth_required_at_start_test.py, client_auth_required_at_start_test.py.)
"""

import os

import pytest
from click.testing import CliRunner
from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from opal_common.authentication.types import EncryptionKeyFormat, PrivateKey
from opal_common.confi import Confi, confi
from pydantic import BaseModel

KEY = ed25519.Ed25519PrivateKey.generate()
KEY_TEXT = KEY.private_bytes(Encoding.PEM, PrivateFormat.OpenSSH, NoEncryption()).decode()


class _Retry(BaseModel):
    attempts: int


class _SampleConfig(Confi):
    NAME = confi.str("NAME", "default", flags=["-n"])
    COUNT = confi.int("COUNT", 1)
    ENABLED = confi.bool("ENABLED", default=True)
    ITEMS = confi.list("ITEMS", ["default"])
    RETRY = confi.model("RETRY", _Retry, _Retry(attempts=1))
    KEY_FORMAT = confi.enum("KEY_FORMAT", EncryptionKeyFormat, EncryptionKeyFormat.pem)
    SIGNING_KEY = confi.delay(
        lambda KEY_FORMAT=None: confi.private_key("SIGNING_KEY", None, key_format=KEY_FORMAT)  # noqa: N803  # names the setting it reads
    )


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """The environment of the test, which the process does not keep."""
    environment = dict(os.environ)
    monkeypatch.setattr(os, "environ", environment)
    return environment


def _run_with(*args: str) -> _SampleConfig:
    """The settings of a process run with these options."""
    config = _SampleConfig(prefix="SAMPLE_")
    result = CliRunner().invoke(config.get_cli_object(), list(args))
    assert result.exit_code == 0, result.output
    return config


def _new_process() -> _SampleConfig:
    return _SampleConfig(prefix="SAMPLE_")


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("NAME", ["-n", " it's a=b\n"]),
        ("NAME", ["--name", ""]),
        ("COUNT", ["--count", "5"]),
        ("ENABLED", ["--enabled", "off"]),
        ("ENABLED", ["--enabled", ""]),
        ("ITEMS", ["--items", "a, b"]),
        ("ITEMS", ["--items", '["a,b", "c"]']),
        ("RETRY", ["--retry", '{"attempts": 7}']),
        ("KEY_FORMAT", ["--key-format", "ssh"]),
    ],
)
def test_a_new_process_reads_an_option_as_it_was_given(name: str, args: list[str]) -> None:
    config = _run_with(*args)
    assert getattr(config, name) != getattr(_new_process(), name)

    config.export_options()

    assert getattr(_new_process(), name) == getattr(config, name)


def test_a_new_process_reads_a_key_option_in_its_format() -> None:
    _run_with("--signing-key", KEY_TEXT, "--key-format", "ssh").export_options()

    key = _new_process().SIGNING_KEY

    assert isinstance(key, PrivateKey)
    assert key.public_key() == KEY.public_key()


def test_only_the_options_given_are_exported(
    environment: dict[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    environment["SAMPLE_NAME"] = "from the variable"
    environment["SAMPLE_ITEMS"] = "a,b"
    before = dict(environment)

    config = _run_with("--name", "from the option", "--count", "5")
    assert environment == before
    config.export_options()

    assert environment == {**before, "SAMPLE_NAME": "from the option", "SAMPLE_COUNT": "5"}
    assert caplog.records == []
