"""The server images' known_hosts for github.com.

That file (``scripts/github_known_hosts``) holds GitHub's published SSH host keys, and
nothing else.

GitHub publishes the keys' SHA256 fingerprints at
https://api.github.com/meta (``ssh_key_fingerprints``) and in its docs
("GitHub's SSH key fingerprints"). When GitHub rotates a key, update both the
file and these fingerprints from there.
"""

import base64
import hashlib
from pathlib import Path

KNOWN_HOSTS = Path(__file__).resolve().parents[4] / "scripts" / "github_known_hosts"

GITHUB_FINGERPRINTS = {
    "ssh-ed25519": "SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU",
    "ecdsa-sha2-nistp256": "SHA256:p2QAMXNIC1TJYWeIOttrVc98/R1BUFWu3/LiyKgUfQM",
    "ssh-rsa": "SHA256:uNiVztksCsDhcc0u9e8BujQXVUpKZIDTMczCvj3tD2s",
}


def _fingerprint(key: str) -> str:
    """OpenSSH's SHA256 fingerprint of a base64 public key blob."""
    digest = hashlib.sha256(base64.b64decode(key, validate=True)).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


def test_the_file_holds_exactly_githubs_published_host_keys() -> None:
    entries = [line.split() for line in KNOWN_HOSTS.read_text().splitlines()]

    assert [hosts for hosts, _type, _key in entries] == ["github.com"] * 3
    assert {key_type: _fingerprint(key) for _hosts, key_type, key in entries} == (
        GITHUB_FINGERPRINTS
    )
