import logging
import os
from pathlib import Path

from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import serialization
from opal_common.authentication.types import EncryptionKeyFormat, PrivateKey, PublicKey

logger = logging.getLogger("opal.authentication")


def to_bytes(key: str, encoding: str = "utf-8") -> bytes:
    """Crypto lib expect 'bytes' keys, convert 'str' keys to 'bytes'."""
    return key.encode(encoding)


def maybe_decode_multiline_key(key: str) -> bytes:
    r"""Reverses the encoding of a multiline key passed via env var, if it has one.

    If key contents are passed via env var, we allow to encode multiline
    keys with a simple replace of each newline (\n) char with underscore (_).

    this method detects if the provided key contains such encoding, and
    if so reverses it.
    """
    if "\n" not in key:
        key = key.replace("_", "\n")
        if not key.endswith("\n"):
            key = key + "\n"
    return to_bytes(key)


def _key_file_contents(value: str) -> bytes | None:
    """The contents of the key file ``value`` names, or None when it names no file."""
    # os.path, not pathlib: Path drops a trailing slash that os.path.isfile refuses.
    key_path = os.path.expanduser(value)  # noqa: PTH111
    if not os.path.isfile(key_path):  # noqa: PTH113
        return None
    return Path(key_path).read_bytes()


def cast_private_key(
    value: str | PrivateKey | None,
    key_format: EncryptionKeyFormat | None,
    passphrase: str | None = None,
) -> PrivateKey | None:
    """Parse a string into a valid cryptographic private key.

    the string can represent a file path in which the key exists, or the
    actual key contents.
    """
    if value is None:
        return None

    if isinstance(value, PrivateKey):
        return value

    raw_key = _key_file_contents(value)
    if raw_key is None:
        return load_private_key_from_text(value, key_format, passphrase)
    return _load_private_key(raw_key, key_format, passphrase)


def load_private_key_from_text(
    key_text: str,
    key_format: EncryptionKeyFormat | None,
    passphrase: str | None = None,
) -> PrivateKey | None:
    """Load a private key from its text; text that names a file is read as key text too.

    Args:
        key_text: The key, multiline or in the one-line form with each newline
            written as an underscore.
        key_format: The format to load it in.
        passphrase: The key's passphrase, if it has one.

    Returns:
        The key, or None for a format this function does not load.

    Raises:
        ValueError: the text is not a key in ``key_format``.
    """
    return _load_private_key(maybe_decode_multiline_key(key_text), key_format, passphrase)


def _load_private_key(
    raw_key: bytes,
    key_format: EncryptionKeyFormat | None,
    passphrase: str | None,
) -> PrivateKey | None:
    password = None if passphrase is None else passphrase.encode("utf-8")

    if key_format == EncryptionKeyFormat.pem:
        return serialization.load_pem_private_key(
            raw_key, password=password, backend=default_backend()
        )

    if key_format == EncryptionKeyFormat.ssh:
        # An SSH key can also load as cryptography's MLDSA44Ed25519PrivateKey, which
        # PrivateKey does not list.
        return serialization.load_ssh_private_key(  # ty: ignore[invalid-explicit-return]
            raw_key, password=password, backend=default_backend()
        )

    if key_format == EncryptionKeyFormat.der:
        return serialization.load_der_private_key(
            raw_key, password=password, backend=default_backend()
        )
    return None


def cast_public_key(
    value: str | PublicKey | None, key_format: EncryptionKeyFormat | None
) -> PublicKey | None:
    """Parse a string into a valid cryptographic public key.

    the string can represent a file path in which the key exists, or the
    actual key contents.
    """
    if value is None:
        return None

    if isinstance(value, PublicKey):
        return value

    raw_key = _key_file_contents(value)
    if raw_key is None:
        if key_format == EncryptionKeyFormat.ssh:  # ssh key format is one line
            raw_key = to_bytes(value)
        else:
            raw_key = maybe_decode_multiline_key(value)

    if key_format == EncryptionKeyFormat.pem:
        return serialization.load_pem_public_key(raw_key, backend=default_backend())

    if key_format == EncryptionKeyFormat.ssh:
        # An SSH key can also load as cryptography's MLDSA44Ed25519PublicKey, which
        # PublicKey does not list.
        return serialization.load_ssh_public_key(  # ty: ignore[invalid-explicit-return]
            raw_key, backend=default_backend()
        )

    if key_format == EncryptionKeyFormat.der:
        return serialization.load_der_public_key(raw_key, backend=default_backend())
    return None
