"""The engines' health checks release the connection of the response they ask for."""

import asyncio
import gc
import warnings

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from aiohttp.typedefs import Handler
from opal_client.config import opal_client_config
from opal_client.engine.runner import CedarRunner, OpaRunner
from opal_client.policy.options import ConnRetryOptions


def _healthy_with_a_late_body(body_may_go: asyncio.Event) -> Handler:
    """Answers 200, and sends the body only once ``body_may_go`` is set.

    A body that comes with the headers would hide a response that is never
    released: aiohttp releases the connection itself at the body's end.
    """

    async def answer(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(headers={"Content-Length": "2"})
        await response.prepare(request)
        await body_may_go.wait()
        await response.write(b"{}")
        return response

    return answer


@pytest.mark.asyncio
@pytest.mark.parametrize("runner_class", [OpaRunner, CedarRunner])
async def test_a_health_check_leaves_no_connection_open(
    monkeypatch: pytest.MonkeyPatch, runner_class: type[OpaRunner | CedarRunner]
) -> None:
    # The check's own time limit only ends a wait for headers that never come.
    monkeypatch.setattr(
        opal_client_config, "POLICY_STORE_CONN_RETRY", ConnRetryOptions(wait_time=30)
    )
    body_may_go = asyncio.Event()
    app = web.Application()
    app.router.add_get("/{path:.*}", _healthy_with_a_late_body(body_may_go))
    async with TestServer(app) as server:
        monkeypatch.setattr(
            opal_client_config, "POLICY_STORE_URL", str(server.make_url("")).rstrip("/")
        )
        try:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                healthy = await runner_class().health_check()
                gc.collect()
        finally:
            body_may_go.set()

    assert healthy
    assert [str(w.message) for w in caught if "Unclosed connection" in str(w.message)] == []
