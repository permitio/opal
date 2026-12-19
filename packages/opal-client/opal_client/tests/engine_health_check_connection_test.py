"""The engines' health checks release the connection of the response they ask for."""

import asyncio
import gc
import warnings

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.config import opal_client_config
from opal_client.engine.runner import CedarRunner, OpaRunner


async def _healthy_with_a_late_body(request: web.Request) -> web.StreamResponse:
    """Answers 200, and sends the body only after the headers were read.

    A body that comes with the headers would hide a response that is never
    released: aiohttp releases the connection itself at the body's end.
    """
    response = web.StreamResponse(headers={"Content-Length": "2"})
    await response.prepare(request)
    await asyncio.sleep(0.2)
    await response.write(b"{}")
    return response


@pytest.mark.asyncio
@pytest.mark.parametrize("runner_class", [OpaRunner, CedarRunner])
async def test_a_health_check_leaves_no_connection_open(
    monkeypatch: pytest.MonkeyPatch, runner_class: type[OpaRunner | CedarRunner]
) -> None:
    app = web.Application()
    app.router.add_get("/{path:.*}", _healthy_with_a_late_body)
    async with TestServer(app) as server:
        monkeypatch.setattr(
            opal_client_config, "POLICY_STORE_URL", str(server.make_url("")).rstrip("/")
        )
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            healthy = await runner_class().health_check()
            gc.collect()

    assert healthy
    assert [str(w.message) for w in caught if "Unclosed connection" in str(w.message)] == []
