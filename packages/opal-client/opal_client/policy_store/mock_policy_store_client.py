import asyncio
import json
from typing import Any, override

import jsonpatch
from opal_client.policy_store.base_policy_store_client import (
    BasePolicyStoreClient,
    JsonableValue,
)
from opal_client.utils import exclude_none_fields
from opal_common.schemas.policy import (
    PolicyBundle,  # noqa: TC002  # store method annotations are evaluated at runtime
)
from opal_common.schemas.store import (  # noqa: TC002  # store method annotations are evaluated at runtime
    JSONPatchAction,
    StoreTransaction,
)
from pydantic import (
    BaseModel,  # noqa: TC002  # store method annotations are evaluated at runtime
)


class MockPolicyStoreClient(BasePolicyStoreClient):
    """A naive mock policy and policy-data store for tests."""

    def __init__(self) -> None:
        super().__init__()
        self._has_data_event: asyncio.Event | None = None
        self._data: dict[str, Any] = {}

    @property
    def has_data_event(self) -> asyncio.Event:
        """The event set whenever data is written to the store."""
        if self._has_data_event is None:
            self._has_data_event = asyncio.Event()
        return self._has_data_event

    @override
    async def set_policy(
        self, policy_id: str, policy_code: str, transaction_id: str | None = None
    ) -> None:
        pass

    @override
    async def get_policy(self, policy_id: str) -> str | None:
        pass

    @override
    async def delete_policy(self, policy_id: str, transaction_id: str | None = None) -> None:
        pass

    @override
    async def get_policy_module_ids(self) -> list[str]:  # ty: ignore[invalid-implicit-return-in-function-with-stub-body]  # returns None, as before
        pass

    @override
    async def set_policies(self, bundle: PolicyBundle, transaction_id: str | None = None) -> None:
        pass

    @override
    async def get_policy_version(self) -> str | None:
        return None

    @override
    async def set_policy_data(
        self,
        policy_data: JsonableValue,
        path: str = "",
        transaction_id: str | None = None,
    ) -> None:
        self._data[path] = policy_data
        self.has_data_event.set()

    async def patch_policy_data(
        self,
        policy_data: list[JSONPatchAction],
        path: str = "",
        transaction_id: str | None = None,  # noqa: ARG002  # the transaction proxy passes it
    ) -> None:
        """Apply the JSON-patch actions ``policy_data`` at ``path`` of the data."""
        for i, _ in enumerate(policy_data):
            if path != "/":
                policy_data[i].path = path + policy_data[i].path
        patch = jsonpatch.JsonPatch.from_string(json.dumps(exclude_none_fields(policy_data)))
        patch.apply(self._data, in_place=True)
        self.has_data_event.set()

    @override
    async def get_data(self, path: str | None = None) -> object:
        if path is None or path == "":
            return self._data
        return self._data[path]

    @override
    async def get_data_with_input(self, path: str, input: BaseModel) -> dict[str, Any]:
        return {}

    @override
    async def delete_policy_data(self, path: str = "", transaction_id: str | None = None) -> None:
        if not path:
            self._data = {}
        else:
            del self._data[path]

    async def wait_for_data(self) -> None:
        """Wait until the store has data set in it."""
        await self.has_data_event.wait()

    @override
    async def init_healthcheck_policy(
        self, policy_id: str, policy_code: str, data_updater_enabled: bool = True
    ) -> None:
        pass

    @override
    async def log_transaction(self, transaction: StoreTransaction) -> None:
        pass

    @override
    async def is_healthy(self) -> bool:
        return self.has_data_event.is_set()
