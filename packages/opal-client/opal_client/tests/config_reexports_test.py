"""Downstream integrators import these names from opal_client.config, so the
module keeps them, also those it imports from elsewhere and does not use
itself.

A re-exported name is the very object of the module that defines it. For
opal_common_config this means that settings applied through the client's
module reach the common settings that OPAL reads.
"""

import opal_client.config
import pytest
from opal_client.policy.options import ConnRetryOptions
from opal_client.policy_store.schemas import PolicyStoreAuth
from opal_common.config import opal_common_config

REEXPORTED = {
    "ConnRetryOptions": ConnRetryOptions,
    "PolicyStoreAuth": PolicyStoreAuth,
    "opal_common_config": opal_common_config,
}

DEFINED_HERE = ["EngineLogFormat", "OpalClientConfig", "opal_client_config"]


@pytest.mark.parametrize("name", sorted(REEXPORTED))
def test_reexported_name_is_the_defining_modules_object(name):
    assert getattr(opal_client.config, name) is REEXPORTED[name]


@pytest.mark.parametrize("name", DEFINED_HERE)
def test_defined_name_is_importable(name):
    assert hasattr(opal_client.config, name)
