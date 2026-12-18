"""A policy source made without an address, as when POLICY_REPO_URL or POLICY_BUNDLE_URL is unset.

The server's watcher factory passes None then. A git source refuses it when made; an API
source is made, and an AWS S3 signature, which needs the server's host, is refused.
"""

from pathlib import Path  # noqa: TC003  # plain imports in tests

import pytest
from opal_common.sources.api_policy_source import ApiPolicySource
from opal_common.sources.git_policy_source import GitPolicySource
from opal_server.config import PolicyBundleServerType


def test_a_git_source_without_an_address_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="must provide repo url"):
        GitPolicySource(None, tmp_path / "clone")


def test_an_api_source_without_an_address_is_made(tmp_path: Path) -> None:
    source = ApiPolicySource(None, str(tmp_path / "clone"))

    assert source.remote_source_url is None


def test_an_s3_signature_without_the_server_address_is_refused(tmp_path: Path) -> None:
    source = ApiPolicySource(
        None,
        str(tmp_path / "clone"),
        token_id="key-id",
        region="us-east-1",
        bundle_server_type=PolicyBundleServerType.AWS_S3,
    )

    with pytest.raises(TypeError, match="POLICY_BUNDLE_URL"):
        source.build_auth_headers("secret", "bundle.tar.gz")
