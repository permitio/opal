"""Downstream integrators import these names from opal_client.config.

opal_client.config imports them from elsewhere and does not use some of them itself, so the
module keeps them. The names it defines are imported across the repository.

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


@pytest.mark.parametrize("name", sorted(REEXPORTED))
def test_reexported_name_is_the_defining_modules_object(name: str) -> None:
    assert getattr(opal_client.config, name) is REEXPORTED[name]
