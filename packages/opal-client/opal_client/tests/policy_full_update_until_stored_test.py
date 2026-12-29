"""A forced policy update stays a full one until a full bundle is in the store.

The client forces a full update when the inline engine restarts, which leaves the engine empty. When
the server is down at that moment the update fails, and the next one (the reconnect's) used to ask
for a diff from the version the store had before the restart: an engine with no policy got nothing.
"""

from typing import override

import aiohttp
import pytest
from opal_client.client import OpalClient
from opal_client.policy.updater import PolicyUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common.schemas.policy import PolicyBundle

HASH = "b" * 40


class _Store(MockPolicyStoreClient):
    """A store that keeps its policy version, and refuses bundles while ``failing``."""

    def __init__(self) -> None:
        super().__init__()
        self.version: str | None = HASH
        self.failing = False

    @override
    async def get_policy_version(self) -> str | None:
        return self.version

    @override
    async def set_policies(self, bundle: PolicyBundle, transaction_id: str | None = None) -> None:
        if self.failing:
            msg = "the store refused the bundle"
            raise RuntimeError(msg)
        self.version = bundle.hash


class _Server:
    """The policy fetcher: records the hash each fetch is a diff from, and fails while ``down``."""

    policy_endpoint_url = "http://opal-server.example.com/policy"

    def __init__(self) -> None:
        self.asked: list[str | None] = []
        self.down = False

    async def fetch_policy_bundle(
        self, _directories: list[str], base_hash: str | None = None
    ) -> PolicyBundle:
        self.asked.append(base_hash)
        if self.down:
            raise aiohttp.ClientConnectionError
        return PolicyBundle(
            manifest=[], hash=HASH, old_hash=base_hash, data_modules=[], policy_modules=[]
        )


def _updater(monkeypatch: pytest.MonkeyPatch, store: _Store, server: _Server) -> PolicyUpdater:
    updater = PolicyUpdater(
        token="client-token", pubsub_url="ws://127.0.0.1:1/ws", policy_store=store
    )
    monkeypatch.setattr(updater, "_policy_fetcher", server)
    return updater


@pytest.mark.asyncio
async def test_after_a_forced_update_the_server_missed_the_next_one_is_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _Server()
    updater = _updater(monkeypatch, _Store(), server)
    server.down = True
    await updater.update_policy(None, force_full_update=True)
    server.down = False

    await updater.update_policy(None, force_full_update=False)
    await updater.update_policy(None, force_full_update=False)

    assert server.asked == [None, None, HASH]


@pytest.mark.asyncio
async def test_after_a_forced_update_the_store_refused_the_next_one_is_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, server = _Store(), _Server()
    updater = _updater(monkeypatch, store, server)
    store.failing = True
    with pytest.raises(RuntimeError, match="the store refused the bundle"):
        await updater.update_policy(None, force_full_update=True)
    store.failing = False

    await updater.update_policy(None, force_full_update=False)

    assert server.asked == [None, None]


@pytest.mark.asyncio
async def test_a_missed_update_that_was_not_forced_leaves_the_next_one_a_diff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _Server()
    updater = _updater(monkeypatch, _Store(), server)
    server.down = True
    await updater.update_policy(None, force_full_update=False)
    server.down = False

    await updater.update_policy(None, force_full_update=False)

    assert server.asked == [HASH, HASH]


@pytest.mark.asyncio
async def test_a_restart_with_the_server_connection_off_makes_the_next_update_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, server = _Store(), _Server()
    updater = _updater(monkeypatch, store, server)
    client = OpalClient(policy_store=store, policy_updater=updater, data_updater=False)
    client.opal_server_connectivity_disabled = True
    await client._rehydrate_policy()
    client.opal_server_connectivity_disabled = False

    await updater.update_policy(None, force_full_update=False)

    assert server.asked == [None]


@pytest.mark.parametrize("forced", [True, False])
@pytest.mark.asyncio
async def test_a_bundle_that_an_engine_restart_cut_in_two_was_not_stored(
    monkeypatch: pytest.MonkeyPatch, *, forced: bool
) -> None:
    """The files written before the restart are lost, and the ones after it were stored."""

    class Restarted(_Store):
        restarts_left = 1

        @override
        async def set_policies(
            self, bundle: PolicyBundle, transaction_id: str | None = None
        ) -> None:
            if self.restarts_left:
                self.restarts_left -= 1
                client._on_engine_restart()
            await super().set_policies(bundle)

    store, server = Restarted(), _Server()
    updater = _updater(monkeypatch, store, server)
    client = OpalClient(policy_store=store, policy_updater=updater, data_updater=False)

    with pytest.raises(ConnectionError, match="restarted"):
        await updater.update_policy(None, force_full_update=forced)
    assert updater.needs_full_update
    assert updater.has_half_stored_bundle

    await updater.update_policy(None, force_full_update=False)
    assert server.asked[1:] == [None]
    assert not updater.needs_full_update
    assert not updater.has_half_stored_bundle
