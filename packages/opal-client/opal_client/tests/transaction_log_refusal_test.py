"""end_transaction logs a transaction with remote statuses only with its id and actions."""

import pytest
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient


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


@pytest.mark.asyncio
async def test_remote_statuses_with_no_actions_yet_are_logged() -> None:
    store = MockPolicyStoreClient()

    await store.end_transaction(
        transaction_id="t1",
        actions=[],
        remotes_status=[
            {"remote_url": "https://data.example.test", "succeed": False, "error": "down"}
        ],
    )


@pytest.mark.asyncio
async def test_nothing_to_log_is_skipped() -> None:
    store = MockPolicyStoreClient()

    await store.end_transaction()
