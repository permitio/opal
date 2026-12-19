"""The client derives its websocket URLs from OPAL_SERVER_URL by changing the scheme only.

http:// becomes ws:// and https:// becomes wss://, in any case.
The host, port, path and query are kept byte for byte, even where they contain
"http", and a URL with any other scheme is kept as given.
"""

import os

import pytest
from opal_client.config import OpalClientConfig
from opal_common.config import opal_common_config


def _load(monkeypatch: pytest.MonkeyPatch, **env: str) -> OpalClientConfig:
    for name in [name for name in os.environ if name.startswith("OPAL_")]:
        monkeypatch.delenv(name)
    for key, value in env.items():
        monkeypatch.setenv(f"OPAL_{key}", value)
    # OpalClientConfig.on_load adds to this list of the common config.
    monkeypatch.setattr(
        opal_common_config,
        "LOG_MODULE_EXCLUDE_LIST",
        list(opal_common_config.LOG_MODULE_EXCLUDE_LIST),
    )
    return OpalClientConfig(prefix="OPAL_")


@pytest.mark.parametrize(
    ("server_url", "ws_url"),
    [
        ("http://localhost:7002", "ws://localhost:7002"),
        ("https://opal.example.com", "wss://opal.example.com"),
        ("HTTPS://Opal.Example.com", "wss://Opal.Example.com"),
        ("Http://opal.example.com", "ws://opal.example.com"),
        ("https://opal.httpgw.example", "wss://opal.httpgw.example"),
        ("https://httpserver.example/opal", "wss://httpserver.example/opal"),
        (
            "http://opal-https-proxy.internal:7002",
            "ws://opal-https-proxy.internal:7002",
        ),
        (
            "https://opal.example.com:8443/http/HTTPS?next=http://x&mode=https",
            "wss://opal.example.com:8443/http/HTTPS?next=http://x&mode=https",
        ),
    ],
)
def test_the_websocket_url_changes_only_the_scheme(
    monkeypatch: pytest.MonkeyPatch, server_url: str, ws_url: str
) -> None:
    config = _load(monkeypatch, SERVER_URL=server_url)

    assert ws_url == config.SERVER_WS_URL
    assert f"{ws_url}/ws" == config.SERVER_PUBSUB_URL


@pytest.mark.parametrize(
    "server_url",
    [
        "ws://opal.httpgw.example:7002",
        "wss://httpserver.example/opal",
        "WSS://opal.example.com",
        "opal-http.example:7002",
    ],
)
def test_a_server_url_without_an_http_scheme_is_kept_as_given(
    monkeypatch: pytest.MonkeyPatch, server_url: str
) -> None:
    config = _load(monkeypatch, SERVER_URL=server_url)

    assert server_url == config.SERVER_WS_URL
    assert f"{server_url}/ws" == config.SERVER_PUBSUB_URL


def test_the_default_server_url_gives_the_default_websocket_urls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _load(monkeypatch)

    assert config.SERVER_WS_URL == "ws://localhost:7002"
    assert config.SERVER_PUBSUB_URL == "ws://localhost:7002/ws"


def test_set_websocket_urls_are_used_as_given(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _load(
        monkeypatch,
        SERVER_URL="https://opal.example.com",
        SERVER_WS_URL="wss://httpgw.example/opal",
        SERVER_PUBSUB_URL="wss://https-pubsub.example/ws",
    )

    assert config.SERVER_WS_URL == "wss://httpgw.example/opal"
    assert config.SERVER_PUBSUB_URL == "wss://https-pubsub.example/ws"
