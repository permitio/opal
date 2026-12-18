"""A scope's SSH key is checked as key text: a key that names a file on the server is refused."""

from pathlib import Path  # noqa: TC003  # plain imports in tests

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from fastapi import HTTPException
from opal_common.authentication.types import EncryptionKeyFormat
from opal_common.schemas.policy_source import GitPolicyScopeSource, SSHAuthData
from opal_common.schemas.scopes import Scope
from opal_server.scopes.api import verify_private_key, verify_private_key_or_throw

KEY_OPENSSH = (
    ed25519.Ed25519PrivateKey.generate()
    .private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.OpenSSH,
        serialization.NoEncryption(),
    )
    .decode()
)


def _scope(private_key: str) -> Scope:
    return Scope(
        scope_id="s1",
        policy=GitPolicyScopeSource(
            source_type="git",
            url="git@git.example.test:org/repo.git",
            auth=SSHAuthData(username="git", private_key=private_key),
        ),
    )


def test_a_scope_key_given_as_text_is_accepted() -> None:
    verify_private_key_or_throw(_scope(KEY_OPENSSH))


def test_a_scope_key_that_names_a_key_file_is_refused(tmp_path: Path) -> None:
    # The file's name ends in a newline, so the path passes the check for newlines and
    # reaches the key check, which reads it as key text.
    key_file = tmp_path / "id_ed25519\n"
    key_file.write_text(KEY_OPENSSH)

    with pytest.raises(HTTPException) as refused:
        verify_private_key_or_throw(_scope(str(key_file)))

    assert refused.value.status_code == 422
    assert refused.value.detail == {"error": "private key is invalid"}


@pytest.mark.parametrize("key_format", [EncryptionKeyFormat.ssh, EncryptionKeyFormat.pem])
def test_a_key_file_path_does_not_verify(tmp_path: Path, key_format: EncryptionKeyFormat) -> None:
    key_file = tmp_path / "id_ed25519"
    key_file.write_text(KEY_OPENSSH)

    assert verify_private_key(KEY_OPENSSH, EncryptionKeyFormat.ssh)
    assert not verify_private_key(str(key_file), key_format)
