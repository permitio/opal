"""``OPAL_WS_ALLOWED_ORIGINS``: which web origins may open ``/ws``.

A browser sends the page's origin in the handshake's ``Origin`` header;
opal-client and other programs send none. When the setting lists origins, a
handshake whose ``Origin`` is not one of them is refused (403) with a
WARNING; one without ``Origin`` is not affected. Empty, the default, checks
nothing.
"""

from typing import TYPE_CHECKING

import pytest
import websockets
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.utils import get_authorization_header
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.tests.scoped_topic_subscriptions_test import (
    _app,
    _pubsub,
    _serving,
    _token,
)
from websockets.typing import Origin

if TYPE_CHECKING:
    from websockets.asyncio.client import ClientConnection

pytestmark = pytest.mark.filterwarnings("ignore:The `copy` method is deprecated:DeprecationWarning")

SITE = "https://admin.example.com"


async def _connect(host: str, origin: str | None = None) -> ClientConnection:
    return await websockets.connect(
        f"ws://{host}/ws",
        additional_headers=[get_authorization_header(_token(peer_type="client"))],
        origin=None if origin is None else Origin(origin),
    )


async def _connects(host: str, origin: str | None = None) -> bool:
    try:
        peer = await _connect(host, origin)
    except websockets.exceptions.InvalidStatus as refused:
        status = refused.response.status_code
    else:
        await peer.close()
        return True
    assert status == 403
    return False


@pytest.mark.asyncio
async def test_by_default_any_origin_connects() -> None:
    async with _serving(_app(_pubsub())) as host:
        assert await _connects(host, "https://anywhere.example")
        assert await _connects(host)


@pytest.mark.asyncio
async def test_with_origins_listed_only_those_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "WS_ALLOWED_ORIGINS", [SITE])
    with capture_records() as logs:
        async with _serving(_app(_pubsub())) as host:
            assert await _connects(host, SITE)
            assert not await _connects(host, "https://other.example")
            assert await _connects(host)
    [line] = starting_with(logs.emitted, "Refused a /ws connection")
    assert line["level"].name == "WARNING"
    assert "https://other.example" in line["message"]


def test_no_origin_is_checked_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPAL_WS_ALLOWED_ORIGINS", raising=False)
    assert OpalServerConfig(prefix="OPAL_").WS_ALLOWED_ORIGINS == []
