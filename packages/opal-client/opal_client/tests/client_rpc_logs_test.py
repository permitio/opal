"""OPAL_NO_RPC_LOGS on the client.

At DEBUG the websocket RPC and pub/sub libraries log every message they
handle, whole: a data update with its entries' fetch headers, for one.
With OPAL_NO_RPC_LOGS on (the default, as on the server) the client
keeps those libraries at INFO, so their DEBUG records are dropped and
their connection lifecycle records kept. Off, their DEBUG records reach
the client's logs.
"""

import logging
from typing import TYPE_CHECKING

import pytest
from fastapi_websocket_rpc.logger import get_logger as get_rpc_library_logger
from opal_client.client import OpalClient
from opal_client.config import opal_client_config
from opal_common.tests.redaction_fixtures import capture_logs

if TYPE_CHECKING:
    from collections.abc import Iterator

FAKE_HEADER = "Bearer FAKE-FETCH-HEADER-for-tests"


@pytest.fixture
def restore_stdlib_logging() -> Iterator[None]:
    """OpalClient routes stdlib logging into loguru; put it back afterwards."""
    root = logging.getLogger()
    rpc_logger = logging.getLogger("fastapi_ws_rpc")
    saved = (list(root.handlers), root.level, rpc_logger.level)
    rpc_logger.setLevel(logging.NOTSET)
    try:
        yield
    finally:
        root.handlers[:] = saved[0]
        root.setLevel(saved[1])
        rpc_logger.setLevel(saved[2])


def _client_with_no_rpc_logs(monkeypatch: pytest.MonkeyPatch, *, value: bool) -> OpalClient:
    monkeypatch.setattr(opal_client_config, "NO_RPC_LOGS", value, raising=False)
    return OpalClient(inline_opa_enabled=False, data_updater=False, policy_updater=False)  # ty: ignore[invalid-argument-type]  # False: no updater; client.py's annotation lacks it


def _emit_rpc_library_records() -> None:
    channel_logger = get_rpc_library_logger("RPC_CHANNEL")
    pubsub_logger = get_rpc_library_logger("pubsub.PubSubClient")
    channel_logger.debug(
        "Handling RPC request - %s",
        {"request": {"headers": {"Authorization": FAKE_HEADER}}},
    )
    pubsub_logger.debug("notify %s", {"Authorization": FAKE_HEADER})
    channel_logger.info("Connected to PubSub server")


def test_no_rpc_logs_is_on_by_default() -> None:
    assert opal_client_config.NO_RPC_LOGS is True


@pytest.mark.usefixtures("restore_stdlib_logging")
def test_no_rpc_logs_drops_library_debug_records(monkeypatch: pytest.MonkeyPatch) -> None:
    _client_with_no_rpc_logs(monkeypatch, value=True)

    with capture_logs() as logs:
        _emit_rpc_library_records()

    assert any("Connected to PubSub server" in line for line in logs.text)
    assert not any("Handling RPC request" in line for line in logs.text)
    assert not any("notify" in line for line in logs.text)
    assert FAKE_HEADER not in logs.combined


@pytest.mark.usefixtures("restore_stdlib_logging")
def test_library_debug_records_flow_with_no_rpc_logs_off(monkeypatch: pytest.MonkeyPatch) -> None:
    _client_with_no_rpc_logs(monkeypatch, value=False)

    with capture_logs() as logs:
        _emit_rpc_library_records()

    assert any("Handling RPC request" in line for line in logs.text)
    assert any("notify" in line for line in logs.text)
