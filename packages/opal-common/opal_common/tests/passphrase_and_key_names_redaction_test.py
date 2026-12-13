"""A query parameter or key named for a passphrase, a private key or an SSH
key is masked like the other credential names (``is_sensitive_name``), as
OPAL's config printing already masks such settings: in a URL, in log text and
in a dict repr or JSON. Other names that end in ``key`` are kept."""

import pytest
from opal_common.http_utils import (
    is_sensitive_name,
    redact_sensitive_text,
    redact_url,
)

SECRET = "FAKE-SECRET-123"

MASKED = [
    "passphrase",
    "key_passphrase",
    "PASSPHRASE",
    "private_key",
    "PRIVATE-KEY",
    "ssh_key",
    "deploy-ssh-key",
]


@pytest.mark.parametrize("name", MASKED)
def test_the_name_is_sensitive(name):
    assert is_sensitive_name(name)


@pytest.mark.parametrize("name", MASKED)
def test_its_query_parameter_is_masked_in_a_url_and_in_text(name):
    url = f"https://data.example/users?page=2&{name}={SECRET}"
    masked = f"https://data.example/users?page=2&{name}=***"

    assert redact_url(url) == masked
    assert redact_sensitive_text(f"GET {url} failed") == f"GET {masked} failed"


@pytest.mark.parametrize("name", MASKED)
def test_its_value_is_masked_in_a_dict_repr_and_in_json(name):
    as_repr = f"{{'{name}': '{SECRET}', 'user': 'git'}}"
    as_json = f'{{"{name}": "{SECRET}", "user": "git"}}'

    assert redact_sensitive_text(as_repr) == f"{{'{name}': '***', 'user': 'git'}}"
    assert redact_sensitive_text(as_json) == f'{{"{name}": "***", "user": "git"}}'


@pytest.mark.parametrize("name", ["public_key", "monkey", "keys", "passphrase_hint"])
def test_other_names_ending_in_key_are_kept(name):
    url = f"https://data.example/users?{name}=value"

    assert not is_sensitive_name(name)
    assert redact_url(url) == url
