"""Loading a private key from its text, and from a file or its text for config."""

from pathlib import Path  # noqa: TC003  # plain imports in tests

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from opal_common.authentication.casting import cast_private_key, load_private_key_from_text
from opal_common.authentication.types import EncryptionKeyFormat

KEY_PEM = (
    ed25519.Ed25519PrivateKey.generate()
    .private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    .decode()
)


def test_key_text_loads() -> None:
    assert load_private_key_from_text(KEY_PEM, EncryptionKeyFormat.pem) is not None


def test_the_one_line_form_of_key_text_loads() -> None:
    one_line = KEY_PEM.replace("\n", "_")

    assert load_private_key_from_text(one_line, EncryptionKeyFormat.pem) is not None


def test_text_that_names_a_key_file_is_read_as_key_text(tmp_path: Path) -> None:
    key_file = tmp_path / "key.pem"
    key_file.write_text(KEY_PEM)

    with pytest.raises(ValueError, match="Unable to load PEM file"):
        load_private_key_from_text(str(key_file), EncryptionKeyFormat.pem)


def test_config_still_reads_the_key_file_a_value_names(tmp_path: Path) -> None:
    key_file = tmp_path / "key.pem"
    key_file.write_text(KEY_PEM)

    assert cast_private_key(str(key_file), EncryptionKeyFormat.pem) is not None
