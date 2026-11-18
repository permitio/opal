"""One SSH key, however it is written, gets one clone.

The clone id of an SSH source is derived from the key it parses to, not from
its text: the default scope's key comes from OPAL_POLICY_REPO_SSH_KEY through
the loader, which ends it with a newline, while a caller that PUTs scopes on
the same repository may send it without one, with CRLF line ends, with
trailing spaces, or in PEM rather than OpenSSH form. Each such spelling used
to clone the repository once more.

The id is derived from the key's private half: a key that holds another
key's public half but not its private one gets a clone of its own.
"""

import base64
import subprocess

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from opal_common.schemas.policy_source import GitPolicyScopeSource, SSHAuthData
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher

_URL = "git@git.example.test:org/policy.git"


def _id(private_key: str, username: str = "git") -> str:
    return GitPolicyFetcher.source_id(
        GitPolicyScopeSource(
            source_type="git",
            url=_URL,
            branch="main",
            auth=SSHAuthData(username=username, private_key=private_key),
        )
    )


def _ssh_keygen(tmp_path, key_type: str, name: str = "key") -> str:
    path = tmp_path / name
    subprocess.run(
        ["ssh-keygen", "-q", "-t", key_type, "-N", "", "-f", str(path)],
        check=True,
        capture_output=True,
    )
    return path.read_text()


def _loader_form(key: str) -> str:
    """The key as OPAL_POLICY_REPO_SSH_KEY's loader gives it: ``_`` for each
    newline in the setting, and a final newline."""
    key = key.replace("_", "\n")
    return key if key.endswith("\n") else key + "\n"


def _pem(openssh_key: str, private_format) -> str:
    key = serialization.load_ssh_private_key(openssh_key.encode(), password=None)
    return key.private_bytes(
        serialization.Encoding.PEM,
        private_format,
        serialization.NoEncryption(),
    ).decode()


@pytest.mark.parametrize("key_type", ["ed25519", "ecdsa", "rsa"])
def test_one_key_in_every_spelling_gets_one_clone(key_type, tmp_path):
    key = _ssh_keygen(tmp_path, key_type)
    lines = key.strip().split("\n")
    spellings = {
        "loader": _loader_form("_".join(lines)),
        "no final newline": key.rstrip("\n"),
        "crlf": key.replace("\n", "\r\n"),
        "trailing spaces": "\n".join(f"{line}  " for line in lines) + "\n",
        "surrounding blank lines": f"\n\n{key}\n\n",
        "pem pkcs8": _pem(key, serialization.PrivateFormat.PKCS8),
    }
    if key_type != "ed25519":
        spellings["pem traditional"] = _pem(
            key, serialization.PrivateFormat.TraditionalOpenSSL
        )

    ids = {name: _id(text) for name, text in spellings.items()}

    assert set(ids.values()) == {_id(key)}, ids


def test_two_keys_get_two_clones(tmp_path):
    assert _id(_ssh_keygen(tmp_path, "ed25519", "a")) != _id(
        _ssh_keygen(tmp_path, "ed25519", "b")
    )


def test_one_key_for_two_users_gets_two_clones(tmp_path):
    key = _ssh_keygen(tmp_path, "ed25519")

    assert _id(key, "git") != _id(key, "deploy")


def _der_int(value: int) -> bytes:
    body = value.to_bytes(value.bit_length() // 8 + 1, "big")
    return b"\x02" + _der_length(len(body)) + body


def _der_length(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(raw)]) + raw


def _pkcs1(*numbers: int) -> str:
    """A PEM RSA key of these numbers (n, e, d, p, q, dmp1, dmq1, iqmp), as
    given: nothing checks they make one key."""
    body = b"".join(_der_int(v) for v in (0, *numbers))
    der = b"\x30" + _der_length(len(body)) + body
    text = base64.b64encode(der).decode()
    lines = [text[i : i + 64] for i in range(0, len(text), 64)]
    return "\n".join(
        ["-----BEGIN RSA PRIVATE KEY-----", *lines, "-----END RSA PRIVATE KEY-----", ""]
    )


def test_a_key_holding_another_key_s_public_half_gets_a_clone_of_its_own():
    """An RSA key with another key's modulus and primes of its own parses (its
    numbers are not checked against each other), and its public half is the
    other key's: it must not share that key's clone."""
    victim = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    other = rsa.generate_private_key(
        public_exponent=65537, key_size=2048
    ).private_numbers()
    forged = _pkcs1(
        victim.public_key().public_numbers().n,
        65537,
        other.d,
        other.p,
        other.q,
        other.dmp1,
        other.dmq1,
        other.iqmp,
    )
    parsed = serialization.load_pem_private_key(
        forged.encode(), password=None, unsafe_skip_rsa_key_validation=True
    )
    assert parsed.public_key().public_numbers() == victim.public_key().public_numbers()
    victim_text = victim.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ).decode()

    assert _id(forged) != _id(victim_text)
    assert _id(forged) == _id(forged.replace("\n", "\r\n"))


@pytest.mark.parametrize(
    "spelling",
    ["fake key a\n", "fake key a", "fake key a\r\n", "  fake key a  \n\n"],
)
def test_text_that_is_no_key_is_compared_with_its_line_ends_normalized(spelling):
    assert _id(spelling) == _id("fake key a")


def test_text_that_is_no_key_never_shares_a_parsed_key_s_clone(tmp_path):
    key = _ssh_keygen(tmp_path, "ed25519")

    assert _id(key) != _id(key.replace("A", "B", 1))


def test_with_the_setting_off_every_key_keeps_the_url_s_clone(tmp_path, monkeypatch):
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_PER_CREDENTIALS", False)

    assert _id(_ssh_keygen(tmp_path, "ed25519")) == _id("fake key a")
