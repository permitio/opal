"""Which methods of a policy store get the id of the transaction they are called in."""

from typing import Any, override

import pytest
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_client.policy_store.opa_client import affects_transaction


class _CustomStore(MockPolicyStoreClient):
    """A store of one's own, with and without the mark of the stores of OPAL."""

    def __init__(self) -> None:
        super().__init__()
        self.actions: list[str] = []

    async def takes_the_id(self, value: str, transaction_id: str | None = None) -> str:
        return f"{value} in {transaction_id}"

    @affects_transaction
    async def has_the_mark(self, value: str, **named: str) -> str:
        return f"{value} in {named['transaction_id']}"

    async def takes_no_id(self, value: str) -> str:
        return value

    @override
    async def end_transaction(self, *_: Any, **named: Any) -> None:
        self.actions = named["actions"]


@pytest.mark.asyncio
async def test_a_method_gets_the_id_if_it_takes_one_or_has_the_mark() -> None:
    store = _CustomStore()

    async with store.transaction_context("update-1", "data") as transaction:
        assert await transaction.takes_the_id("a") == "a in update-1"
        assert await transaction.has_the_mark("b") == "b in update-1"
        assert await transaction.takes_no_id("c") == "c"

    assert store.actions == ["takes_the_id", "has_the_mark"]
