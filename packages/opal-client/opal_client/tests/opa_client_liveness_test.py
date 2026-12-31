"""Unit tests for the policy-store liveness probe of OpaClient and CedarClient.

These tests cover the four-cell matrix from the spec:

  (a) transactions OK + OPA reachable        -> healthy
  (b) transactions FAILED + OPA reachable    -> unhealthy
  (c) transactions OK + OPA unreachable      -> unhealthy
  (d) recovery from (c): OPA returns         -> healthy

The OPA probe makes a real HTTP call against `POLICY_STORE_URL/health`. We
avoid mocking the client internals and instead spin up a tiny aiohttp server
to control reachability deterministically.

CedarClient shares the probe lifecycle through `LivenessProbeMixin`; its test
covers the Cedar-specific surface: the probe reaches the cedar-agent's `/v1/`
endpoint (matching `CedarRunner.health_check()`) and feeds `is_healthy()`.
"""

import asyncio
import contextlib
from collections.abc import AsyncGenerator

import pytest
from aiohttp import web
from opal_client.config import opal_client_config
from opal_client.policy_store.cedar_client import CedarClient
from opal_client.policy_store.liveness_probe import LivenessProbeMixin
from opal_client.policy_store.opa_client import OpaClient
from opal_client.policy_store.schemas import PolicyStoreAuth
from opal_common.schemas.store import StoreTransaction, TransactionType
from opal_common.tests.keyless_start import free_port
from opal_common.tests.loop_clock import LoopClock
from opal_common.tests.redaction_fixtures import capture_logs

# The probe's interval and timeout: they run out when a test moves the clock past them, never
# because the machine was slow. aiohttp rounds a timeout of 5 seconds or more up to a whole
# second, so a test moves the clock one second further.
_AN_HOUR = 3600
_PAST_AN_HOUR = _AN_HOUR + 1


def _make_transaction(transaction_type: TransactionType, *, success: bool) -> StoreTransaction:
    return StoreTransaction(
        id="test-id",
        actions=["set_policy_data"],
        transaction_type=transaction_type,
        success=success,
        error="" if success else "boom",
    )


def _record_successful_transactions(client: OpaClient) -> None:
    """Mark both policy and data transactions as recently successful."""
    client._transaction_state.process_transaction(
        _make_transaction(TransactionType.policy, success=True)
    )
    client._transaction_state.process_transaction(
        _make_transaction(TransactionType.data, success=True)
    )


def _record_successful_cedar_transactions(client: CedarClient) -> None:
    client._most_recent_policy_transaction = _make_transaction(TransactionType.policy, success=True)
    client._most_recent_data_transaction = _make_transaction(TransactionType.data, success=True)


def _record_failed_data_transaction(client: OpaClient) -> None:
    client._transaction_state.process_transaction(
        _make_transaction(TransactionType.policy, success=True)
    )
    client._transaction_state.process_transaction(
        _make_transaction(TransactionType.data, success=False)
    )


class _ToggleHealthServer:
    """Tiny aiohttp server that exposes one health path.

    The path is `/health` for OPA or `/v1/` for cedar-agent. The handler can
    be flipped between healthy (200), broken (503) or hanging (no answer
    until the server stops) at runtime. ``hung`` is set once a request hangs.
    """

    HEALTHY = "healthy"
    UNHEALTHY_5XX = "unhealthy_5xx"
    UNHEALTHY_HANG = "unhealthy_hang"

    def __init__(self, path: str) -> None:
        self.mode: str = self.HEALTHY
        self.hung = asyncio.Event()
        self._released = asyncio.Event()
        self._path = path
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self.port: int = 0

    async def start(self) -> str:
        app = web.Application()
        app.router.add_get(self._path, self._handle)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        # Let aiohttp bind to an ephemeral port; reading the bound port back
        # avoids the bind-then-close-then-rebind race that
        # `free_port` would have.
        self._site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await self._site.start()
        addresses = self._runner.addresses
        assert addresses, "aiohttp site started without a bound socket"
        port = addresses[0][1]
        assert isinstance(port, int)
        self.port = port
        return f"http://127.0.0.1:{self.port}"

    async def stop(self) -> None:
        self._released.set()  # the server waits for its hung requests to end
        if self._site is not None:
            await self._site.stop()
        if self._runner is not None:
            await self._runner.cleanup()

    async def _handle(self, _request: web.Request) -> web.Response:
        if self.mode == self.HEALTHY:
            return web.Response(status=200, text="ok")
        if self.mode == self.UNHEALTHY_5XX:
            return web.Response(status=503, text="down")
        # UNHEALTHY_HANG: no answer, so the client side hits its own ClientTimeout.
        self.hung.set()
        await self._released.wait()
        return web.Response(status=200, text="ok")


@contextlib.asynccontextmanager
async def _toggle_server(
    path: str = "/health",
) -> AsyncGenerator[tuple[_ToggleHealthServer, str]]:
    server = _ToggleHealthServer(path)
    base_url = await server.start()
    try:
        yield server, base_url
    finally:
        await server.stop()


@contextlib.asynccontextmanager
async def _override_config(**overrides: object) -> AsyncGenerator[None]:
    saved = {key: getattr(opal_client_config, key) for key in overrides}
    try:
        for key, value in overrides.items():
            setattr(opal_client_config, key, value)
        yield
    finally:
        for key, value in saved.items():
            setattr(opal_client_config, key, value)


def _watch_samples(
    monkeypatch: pytest.MonkeyPatch, client: LivenessProbeMixin
) -> asyncio.Queue[bool]:
    """Each reachability the probe sets, in order.

    The probe sets it, logs, then waits an interval: a test that has taken a
    sample from the queue runs on once the probe waits.
    """
    samples: asyncio.Queue[bool] = asyncio.Queue()
    set_engine_reachable = client._set_engine_reachable

    def record(*, value: bool) -> None:
        set_engine_reachable(value=value)
        samples.put_nowait(value)

    monkeypatch.setattr(client, "_set_engine_reachable", record)
    return samples


async def _next_sample(samples: asyncio.Queue[bool]) -> bool:
    """The next reachability the probe sets; its guard starts after the clock was moved."""
    async with asyncio.timeout(30):
        return await samples.get()


def _make_client(
    opa_base_url: str,
    *,
    auth_type: PolicyStoreAuth = PolicyStoreAuth.NONE,
    oauth_client_id: str | None = None,
    oauth_client_secret: str | None = None,
    oauth_server: str | None = None,
) -> OpaClient:
    return OpaClient(
        opa_server_url=opa_base_url,
        opa_auth_token=None,
        auth_type=auth_type,
        oauth_client_id=oauth_client_id,
        oauth_client_secret=oauth_client_secret,
        oauth_server=oauth_server,
        data_updater_enabled=True,
        policy_updater_enabled=True,
        cache_policy_data=False,
        tls_client_cert=None,
        tls_client_key=None,
        tls_ca=None,
    )


def _make_cedar_client(cedar_base_url: str) -> CedarClient:
    return CedarClient(
        cedar_server_url=cedar_base_url,
        cedar_auth_token=None,
        auth_type=PolicyStoreAuth.NONE,
    )


@pytest.mark.asyncio
async def test_healthy_when_transactions_ok_and_engine_reachable() -> None:
    """Matrix cell (a): transactions OK + OPA reachable -> healthy."""
    async with (
        _toggle_server() as (_server, base_url),
        _override_config(
            POLICY_STORE_LIVENESS_PROBE_ENABLED=True,
            POLICY_STORE_LIVENESS_PROBE_INTERVAL_SECONDS=1,
            POLICY_STORE_LIVENESS_PROBE_TIMEOUT_SECONDS=_AN_HOUR,
        ),
    ):
        client = _make_client(base_url)
        _record_successful_transactions(client)
        try:
            await client.start_liveness_probe()
            # The first probe runs synchronously inside
            # `start_liveness_probe`, so reachability is already true here.
            assert client._transaction_state.engine_reachable is True
            assert await client.is_healthy() is True
        finally:
            await client.stop_liveness_probe()


@pytest.mark.asyncio
async def test_unhealthy_when_transactions_failed_even_if_engine_reachable() -> None:
    """Matrix cell (b): transactions FAILED + OPA reachable -> unhealthy."""
    async with (
        _toggle_server() as (_server, base_url),
        _override_config(
            POLICY_STORE_LIVENESS_PROBE_ENABLED=True,
            POLICY_STORE_LIVENESS_PROBE_INTERVAL_SECONDS=1,
            POLICY_STORE_LIVENESS_PROBE_TIMEOUT_SECONDS=_AN_HOUR,
        ),
    ):
        client = _make_client(base_url)
        _record_failed_data_transaction(client)
        try:
            await client.start_liveness_probe()
            # the first probe runs inside `start_liveness_probe`
            assert client._get_engine_reachable() is True
            assert await client.is_healthy() is False
        finally:
            await client.stop_liveness_probe()


@pytest.mark.asyncio
async def test_unhealthy_when_transactions_ok_but_engine_unreachable_5xx() -> None:
    """Matrix cell (c): transactions OK + OPA returns 5xx -> unhealthy.

    This simulates an OPA that is process-up but answering errors on
    /health.
    """
    async with (
        _toggle_server() as (server, base_url),
        _override_config(
            POLICY_STORE_LIVENESS_PROBE_ENABLED=True,
            POLICY_STORE_LIVENESS_PROBE_INTERVAL_SECONDS=1,
            POLICY_STORE_LIVENESS_PROBE_TIMEOUT_SECONDS=_AN_HOUR,
        ),
    ):
        client = _make_client(base_url)
        _record_successful_transactions(client)
        server.mode = _ToggleHealthServer.UNHEALTHY_5XX
        try:
            await client.start_liveness_probe()
            # the first probe runs inside `start_liveness_probe`
            assert client._get_engine_reachable() is False
            assert await client.is_healthy() is False
        finally:
            await client.stop_liveness_probe()


@pytest.mark.asyncio
async def test_unhealthy_when_engine_hangs_then_recovers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Matrix cell (c) with hang + cell (d) recovery.

    The probe must trip to unhealthy when OPA stops responding within
    the configured timeout, then automatically recover when OPA returns.
    """
    clock = LoopClock()
    async with (
        _toggle_server() as (server, base_url),
        _override_config(
            POLICY_STORE_LIVENESS_PROBE_ENABLED=True,
            POLICY_STORE_LIVENESS_PROBE_INTERVAL_SECONDS=_AN_HOUR,
            POLICY_STORE_LIVENESS_PROBE_TIMEOUT_SECONDS=_AN_HOUR,
        ),
    ):
        client = _make_client(base_url)
        _record_successful_transactions(client)
        samples = _watch_samples(monkeypatch, client)
        try:
            await client.start_liveness_probe()
            # Initially healthy: the first probe, then the loop's, which then waits an interval.
            assert [await _next_sample(samples), await _next_sample(samples)] == [True, True]
            assert await client.is_healthy() is True

            # Simulate OPA hang: the next probe gets no answer until its timeout runs out.
            server.mode = _ToggleHealthServer.UNHEALTHY_HANG
            with capture_logs() as logs:
                clock.advance(_PAST_AN_HOUR)
                async with asyncio.timeout(30):
                    await server.hung.wait()
                clock.advance(_PAST_AN_HOUR)
                assert await _next_sample(samples) is False
            assert await client.is_healthy() is False
            [lost] = [line for line in logs.text if "engine became unreachable" in line]
            assert "WARNING" in lost

            # OPA recovers.
            server.mode = _ToggleHealthServer.HEALTHY
            clock.advance(_PAST_AN_HOUR)
            assert await _next_sample(samples) is True
            assert await client.is_healthy() is True
        finally:
            await client.stop_liveness_probe()


@pytest.mark.asyncio
async def test_an_engine_that_is_away_is_looked_at_every_second(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """However long the interval is, `/healthy` says soon that the engine is back."""
    clock = LoopClock()
    async with (
        _toggle_server() as (server, base_url),
        _override_config(
            POLICY_STORE_LIVENESS_PROBE_ENABLED=True,
            POLICY_STORE_LIVENESS_PROBE_INTERVAL_SECONDS=_AN_HOUR,
            POLICY_STORE_LIVENESS_PROBE_TIMEOUT_SECONDS=_AN_HOUR,
        ),
    ):
        client = _make_client(base_url)
        _record_successful_transactions(client)
        samples = _watch_samples(monkeypatch, client)
        server.mode = _ToggleHealthServer.UNHEALTHY_5XX
        try:
            await client.start_liveness_probe()
            assert [await _next_sample(samples), await _next_sample(samples)] == [False, False]
            clock.advance(1.1)
            assert await _next_sample(samples) is False

            server.mode = _ToggleHealthServer.HEALTHY
            clock.advance(1.1)
            assert await _next_sample(samples) is True
            assert await client.is_healthy() is True
        finally:
            await client.stop_liveness_probe()


@pytest.mark.asyncio
async def test_unhealthy_when_engine_url_unreachable_connection_refused() -> None:
    """OPA process gone (connection refused) -> probe trips to unhealthy."""
    unused_port = free_port()
    async with _override_config(
        POLICY_STORE_LIVENESS_PROBE_ENABLED=True,
        POLICY_STORE_LIVENESS_PROBE_INTERVAL_SECONDS=1,
        POLICY_STORE_LIVENESS_PROBE_TIMEOUT_SECONDS=1,
    ):
        client = _make_client(f"http://127.0.0.1:{unused_port}")
        _record_successful_transactions(client)
        try:
            await client.start_liveness_probe()
            # the first probe runs inside `start_liveness_probe`
            assert client._get_engine_reachable() is False
            assert await client.is_healthy() is False
        finally:
            await client.stop_liveness_probe()


@pytest.mark.asyncio
async def test_probe_disabled_keeps_engine_reachable_true() -> None:
    """With the probe disabled, /healthy is driven only by the transaction state.

    engine_reachable is never flipped.
    """
    async with _override_config(POLICY_STORE_LIVENESS_PROBE_ENABLED=False):
        client = _make_client("http://127.0.0.1:1")  # unreachable on purpose
        _record_successful_transactions(client)
        await client.start_liveness_probe()
        # No task should have been started.
        assert client._liveness_probe_task is None
        # And /healthy should still report healthy because the transaction
        # state is healthy and the probe didn't flip the flag.
        assert await client.is_healthy() is True
        await client.stop_liveness_probe()


@pytest.mark.asyncio
async def test_stop_is_idempotent_and_does_not_raise() -> None:
    async with _override_config(
        POLICY_STORE_LIVENESS_PROBE_ENABLED=True,
        POLICY_STORE_LIVENESS_PROBE_INTERVAL_SECONDS=1,
        POLICY_STORE_LIVENESS_PROBE_TIMEOUT_SECONDS=1,
    ):
        client = _make_client("http://127.0.0.1:1")
        await client.start_liveness_probe()
        # Stopping multiple times is safe.
        await client.stop_liveness_probe()
        await client.stop_liveness_probe()
        assert client._liveness_probe_task is None


@pytest.mark.asyncio
async def test_start_is_idempotent_and_reuses_same_task() -> None:
    """A second `start_liveness_probe` while one is running must be a no-op."""
    async with (
        _toggle_server() as (_server, base_url),
        _override_config(
            POLICY_STORE_LIVENESS_PROBE_ENABLED=True,
            POLICY_STORE_LIVENESS_PROBE_INTERVAL_SECONDS=1,
            POLICY_STORE_LIVENESS_PROBE_TIMEOUT_SECONDS=1,
        ),
    ):
        client = _make_client(base_url)
        try:
            await client.start_liveness_probe()
            first_task = client._liveness_probe_task
            first_session = client._liveness_probe_session
            assert first_task is not None
            assert first_session is not None

            # Second call must not spawn a second task or session.
            await client.start_liveness_probe()
            assert client._liveness_probe_task is first_task
            assert client._liveness_probe_session is first_session
        finally:
            await client.stop_liveness_probe()


@pytest.mark.asyncio
async def test_probe_ignores_oauth_failures() -> None:
    """The probe must not couple to the OAuth token-fetch path.

    With OAuth configured against an unreachable IdP, the probe should
    still report OPA as reachable when OPA itself is up, because OPA's
    `/health` is unauthenticated by default and the probe sends no auth
    headers.
    """
    async with _toggle_server() as (_server, base_url):
        # Point OAuth at an obviously-broken host. If the probe were calling
        # `_get_auth_headers()` the token fetch would hang or fail and the
        # probe would (incorrectly) report unreachable.
        unreachable_oauth_port = free_port()
        async with _override_config(
            POLICY_STORE_LIVENESS_PROBE_ENABLED=True,
            POLICY_STORE_LIVENESS_PROBE_INTERVAL_SECONDS=1,
            POLICY_STORE_LIVENESS_PROBE_TIMEOUT_SECONDS=_AN_HOUR,
        ):
            client = _make_client(
                base_url,
                auth_type=PolicyStoreAuth.OAUTH,
                oauth_client_id="id",
                oauth_client_secret="secret",
                oauth_server=f"http://127.0.0.1:{unreachable_oauth_port}/oauth",
            )
            _record_successful_transactions(client)
            try:
                await client.start_liveness_probe()
                # the first probe runs inside `start_liveness_probe`
                assert client._get_engine_reachable() is True
                assert await client.is_healthy() is True
            finally:
                await client.stop_liveness_probe()


@pytest.mark.asyncio
async def test_recovery_after_cedar_returns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cedar's probe on `/v1/`: reachable, then 503 trips it, then recovers."""
    clock = LoopClock()
    async with (
        _toggle_server("/v1/") as (server, base_url),
        _override_config(
            POLICY_STORE_LIVENESS_PROBE_ENABLED=True,
            POLICY_STORE_LIVENESS_PROBE_INTERVAL_SECONDS=_AN_HOUR,
            POLICY_STORE_LIVENESS_PROBE_TIMEOUT_SECONDS=_AN_HOUR,
        ),
    ):
        client = _make_cedar_client(base_url)
        _record_successful_cedar_transactions(client)
        samples = _watch_samples(monkeypatch, client)
        try:
            await client.start_liveness_probe()
            # the first probe, then the loop's, which then waits an interval
            assert [await _next_sample(samples), await _next_sample(samples)] == [True, True]
            assert await client.is_healthy() is True

            server.mode = _ToggleHealthServer.UNHEALTHY_5XX
            clock.advance(_PAST_AN_HOUR)
            assert await _next_sample(samples) is False
            assert await client.is_healthy() is False

            server.mode = _ToggleHealthServer.HEALTHY
            clock.advance(_PAST_AN_HOUR)
            assert await _next_sample(samples) is True
            assert await client.is_healthy() is True
        finally:
            await client.stop_liveness_probe()
