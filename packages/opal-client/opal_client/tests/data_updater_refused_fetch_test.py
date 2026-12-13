"""A data entry whose fetch the client's HTTP fetch provider refuses.

The provider refuses the fetch when the address the entry's host resolves
to is one the client may not fetch from, and logs that as one WARNING
(``Refused to fetch <url>: <reason>``). The data updater then reports the
entry as not fetched, without an ERROR and a traceback of its own for the
refusal: the policy store's transaction log still records the failed
entry, as it does any failed entry.
"""

import json
import logging
import socket
from unittest.mock import AsyncMock

import pytest
from opal_client.data.updater import DataUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common.config import opal_common_config
from opal_common.schemas.data import DataSourceEntry, DataUpdate
from opal_common.tests.redaction_fixtures import capture_logs

TOPIC = "policy_data"
_real_getaddrinfo = socket.getaddrinfo


@pytest.fixture
def loopback_name(monkeypatch):
    """data.example resolves to 127.0.0.1, which the client may not fetch
    from by default."""

    def getaddrinfo(host, port, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else host
        if name == "data.example":
            address = ("127.0.0.1", int(port or 0))
            return [
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", address)
            ]
        return _real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(opal_common_config, "DATA_UPDATE_ALLOW_LOCAL_ADDRESSES", False)
    monkeypatch.setattr(opal_common_config, "DATA_UPDATE_ALLOWED_HOSTS", [])
    return "data.example"


@pytest.mark.asyncio
async def test_a_refused_fetch_logs_no_error_of_the_updaters_own(loopback_name, caplog):
    url = f"http://{loopback_name}:9/data"
    updater = DataUpdater(
        token="client-token",
        pubsub_url="ws://localhost:1/ws",
        data_sources_config_url="http://localhost:1/data/config",
        policy_store=MockPolicyStoreClient(),
        data_topics=[TOPIC],
        should_send_reports=False,
    )
    entry = DataSourceEntry(url=url, topics=[TOPIC], dst_path="/refused")

    updater._send_reports = AsyncMock()

    await updater._data_fetcher.start()
    try:
        with capture_logs() as logs, caplog.at_level(logging.DEBUG):
            await updater._update_policy_data(DataUpdate(entries=[entry]))
    finally:
        await updater._data_fetcher.stop()

    [report] = updater._send_reports.await_args.args[0]
    assert (report.fetched, report.saved) == (False, False)
    refusals = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
        and record.getMessage().startswith(f"Refused to fetch {url}: ")
    ]
    assert len(refusals) == 1, refusals
    records = [json.loads(line)["record"] for line in logs.serialized]
    errors = [r["message"] for r in records if r["level"]["no"] >= logging.ERROR]
    assert [e for e in errors if not e.startswith("OPA transaction failed")] == []
    assert [r["message"] for r in records if r["exception"]] == []
