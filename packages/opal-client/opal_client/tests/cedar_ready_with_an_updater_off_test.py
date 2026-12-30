"""/ready and /healthy of a Cedar policy store with an updater turned off.

As with OPA, a Cedar store is ready once a transaction of each updater that
is on succeeded; it is healthy when the latest one of each succeeded (and
cedar-agent answers). With OPAL_DATA_UPDATER_ENABLED off no data transaction
ever comes, and with OPAL_POLICY_UPDATER_ENABLED off no policy transaction, so
neither must be waited for then.
"""

import pytest
from opal_client.policy_store.base_policy_store_client import BasePolicyStoreClient
from opal_client.policy_store.policy_store_client_factory import (
    PolicyStoreClientFactory,
)
from opal_client.policy_store.schemas import PolicyStoreTypes
from opal_common.schemas.store import StoreTransaction, TransactionType


def _cedar(*, data_updater_enabled: bool, policy_updater_enabled: bool) -> BasePolicyStoreClient:
    return PolicyStoreClientFactory.create(
        store_type=PolicyStoreTypes.CEDAR,
        url="http://localhost:8180",
        save_to_cache=False,
        data_updater_enabled=data_updater_enabled,
        policy_updater_enabled=policy_updater_enabled,
    )


def _transaction(transaction_type: TransactionType, *, success: bool = True) -> StoreTransaction:
    return StoreTransaction(
        id="t", actions=["set"], transaction_type=transaction_type, success=success
    )


@pytest.mark.asyncio
async def test_with_the_data_updater_off_a_policy_transaction_makes_it_ready() -> None:
    store = _cedar(data_updater_enabled=False, policy_updater_enabled=True)

    await store.log_transaction(_transaction(TransactionType.policy))

    assert await store.is_ready()
    assert await store.is_healthy()


@pytest.mark.asyncio
async def test_with_the_policy_updater_off_a_data_transaction_makes_it_ready() -> None:
    store = _cedar(data_updater_enabled=True, policy_updater_enabled=False)
    assert await store.is_policy_ready()
    assert not await store.is_ready()
    assert not await store.is_healthy()

    await store.log_transaction(_transaction(TransactionType.data))

    assert await store.is_ready()
    assert await store.is_healthy()


@pytest.mark.asyncio
async def test_with_both_updaters_on_it_waits_for_both() -> None:
    store = _cedar(data_updater_enabled=True, policy_updater_enabled=True)

    await store.log_transaction(_transaction(TransactionType.policy))
    assert not await store.is_ready()
    assert not await store.is_healthy()

    await store.log_transaction(_transaction(TransactionType.data))
    assert await store.is_ready()
    assert await store.is_healthy()

    await store.log_transaction(_transaction(TransactionType.data, success=False))
    assert await store.is_ready()
    assert not await store.is_healthy()
