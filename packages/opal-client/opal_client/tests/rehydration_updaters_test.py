"""After an engine restart, the client refreshes through the updaters it holds at that time.

Code that uses OpalClient as a library can put its own updater on a client that is already built.
"""

from collections.abc import Awaitable, Callable
from unittest.mock import AsyncMock, Mock

import pytest
from opal_client.client import OpalClient
from opal_client.data.updater import DataUpdater
from opal_client.engine.runner import CedarRunner, OpaRunner
from opal_client.policy.updater import PolicyUpdater
from opal_client.policy_store.base_policy_store_client import BasePolicyStoreClient
from opal_client.policy_store.schemas import PolicyStoreTypes


def _policy_updater() -> Mock:
    return Mock(spec=PolicyUpdater, trigger_update_policy=AsyncMock())


def _data_updater() -> Mock:
    return Mock(spec=DataUpdater, get_base_policy_data=AsyncMock(), callbacks_reporter=Mock())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("engine", "runner_class", "setup_name"),
    [
        (PolicyStoreTypes.OPA, OpaRunner, "setup_opa_runner"),
        (PolicyStoreTypes.CEDAR, CedarRunner, "setup_cedar_runner"),
    ],
)
async def test_a_restart_refreshes_through_updaters_replaced_after_construction(
    monkeypatch: pytest.MonkeyPatch,
    engine: PolicyStoreTypes,
    runner_class: type[OpaRunner | CedarRunner],
    setup_name: str,
) -> None:
    registered: list[Callable[[], Awaitable[None]]] = []

    def setup(
        *, rehydration_callbacks: list[Callable[[], Awaitable[None]]] | None = None, **_: object
    ) -> Mock:
        registered.extend(rehydration_callbacks or [])
        return Mock(spec=runner_class)

    monkeypatch.setattr(runner_class, setup_name, setup)
    first_policy, first_data = _policy_updater(), _data_updater()
    client = OpalClient(
        policy_store_type=engine,
        policy_store=BasePolicyStoreClient(),
        policy_updater=first_policy,
        data_updater=first_data,
        inline_opa_enabled=engine == PolicyStoreTypes.OPA,
        inline_cedar_enabled=engine == PolicyStoreTypes.CEDAR,
    )
    second_policy, second_data = _policy_updater(), _data_updater()
    client.policy_updater, client.data_updater = second_policy, second_data

    for callback in registered:
        await callback()

    second_policy.trigger_update_policy.assert_awaited_once_with(force_full_update=True)
    second_data.get_base_policy_data.assert_awaited_once_with(
        data_fetch_reason="policy store rehydration"
    )
    first_policy.trigger_update_policy.assert_not_awaited()
    first_data.get_base_policy_data.assert_not_awaited()
