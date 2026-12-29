"""end_transaction logs a transaction with remote statuses only with its id and actions."""

from typing import override

import pytest
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common.schemas.store import StoreTransaction


@pytest.mark.asyncio
async def test_remote_statuses_without_a_transaction_id_are_refused() -> None:
    store = MockPolicyStoreClient()

    with pytest.raises(ValueError, match="with its id and actions"):
        await store.end_transaction(
            actions=["set_policy_data"],
            remotes_status=[
                {"remote_url": "https://data.example.test", "succeed": False, "error": "down"}
            ],
        )


@pytest.mark.asyncio
async def test_remote_statuses_without_actions_are_refused() -> None:
    store = MockPolicyStoreClient()

    with pytest.raises(ValueError, match="with its id and actions"):
        await store.end_transaction(
            transaction_id="t1",
            remotes_status=[
                {"remote_url": "https://data.example.test", "succeed": False, "error": "down"}
            ],
        )


class _RecordingStore(MockPolicyStoreClient):
    """Keeps the transactions it is asked to log."""

    def __init__(self) -> None:
        super().__init__()
        self.logged: list[StoreTransaction] = []

    @override
    async def log_transaction(self, transaction: StoreTransaction) -> None:
        self.logged.append(transaction)


@pytest.mark.asyncio
async def test_a_failed_remote_is_logged_before_any_action() -> None:
    store = _RecordingStore()

    await store.end_transaction(
        transaction_id="t1",
        actions=[],
        remotes_status=[
            {"remote_url": "https://data.example.test", "succeed": False, "error": "down"}
        ],
    )

    (transaction,) = store.logged
    assert transaction.id == "t1"
    assert transaction.success is False
    assert "down" in transaction.error


@pytest.mark.asyncio
async def test_nothing_to_log_is_skipped() -> None:
    store = _RecordingStore()

    await store.end_transaction()
    await store.end_transaction(transaction_id="t1", actions=[])

    assert store.logged == []
