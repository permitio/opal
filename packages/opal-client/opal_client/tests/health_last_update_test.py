"""OPAL_HEALTH_REFLECTS_LAST_UPDATE: /healthy after a failed update.

By default (off) the OPA client is healthy once a policy and a data update
have each succeeded, whatever failed after: a client whose updates keep
failing still reports healthy. With the setting on, it is unhealthy while
the latest policy update, or the latest data update, failed, until one of
that kind succeeds again. The healthcheck policy's ``healthy`` rule in OPA
follows the same state.
"""

import pytest
from opal_client.config import opal_client_config
from opal_client.policy_store.opa_client import OpaClient
from opal_common.schemas.store import StoreTransaction, TransactionType


def _transaction(transaction_type: TransactionType, *, success: bool) -> StoreTransaction:
    return StoreTransaction(
        id="update-id",
        actions=["set_policy_data"],
        transaction_type=transaction_type,
        success=success,
        error="" if success else "fetch failed",
    )


@pytest.fixture
def client() -> OpaClient:
    client = OpaClient(opa_server_url="http://127.0.0.1:1")
    for transaction_type in (TransactionType.policy, TransactionType.data):
        client._transaction_state.process_transaction(_transaction(transaction_type, success=True))
    return client


def _record(client: OpaClient, transaction_type: TransactionType, *, success: bool) -> None:
    client._transaction_state.process_transaction(_transaction(transaction_type, success=success))


def test_the_setting_is_off_by_default() -> None:
    assert opal_client_config.HEALTH_REFLECTS_LAST_UPDATE is False


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [TransactionType.policy, TransactionType.data])
async def test_by_default_a_failed_update_leaves_the_client_healthy(
    client: OpaClient, monkeypatch: pytest.MonkeyPatch, failed: TransactionType
) -> None:
    monkeypatch.setattr(opal_client_config, "HEALTH_REFLECTS_LAST_UPDATE", False, raising=False)

    _record(client, failed, success=False)

    assert await client.is_healthy() is True


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [TransactionType.policy, TransactionType.data])
async def test_with_the_setting_a_failed_update_makes_the_client_unhealthy_until_one_succeeds(
    client: OpaClient, monkeypatch: pytest.MonkeyPatch, failed: TransactionType
) -> None:
    monkeypatch.setattr(opal_client_config, "HEALTH_REFLECTS_LAST_UPDATE", True, raising=False)
    other = TransactionType.data if failed == TransactionType.policy else TransactionType.policy
    assert await client.is_healthy() is True

    _record(client, failed, success=False)
    assert await client.is_healthy() is False

    _record(client, other, success=True)
    assert await client.is_healthy() is False

    _record(client, failed, success=True)
    assert await client.is_healthy() is True
