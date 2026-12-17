"""The server's 404 to a policy bundle request.

The server answers 404 when it has no policy for the request: a scope it
does not store (OPAL_SCOPES_MISSING_SCOPE=not_found), or paths that are not
in the policy repo. Asking again would get the same answer, so the client's
policy fetcher does not retry a 404, and its WARNING names both causes. Other
failures, such as a 503 while the server clones, are retried as before.
"""

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from fastapi import HTTPException
from opal_client.config import opal_client_config
from opal_client.policy.fetcher import PolicyFetcher
from opal_client.policy.options import ConnRetryOptions
from opal_common.tests.redaction_fixtures import CapturedLogs, capture_logs

ATTEMPTS = 3


@pytest.fixture(autouse=True)
def three_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        opal_client_config,
        "POLICY_UPDATER_CONN_RETRY",
        ConnRetryOptions(attempts=ATTEMPTS, wait_time=0),
    )


class _PolicyServer:
    """Answers every GET /policy with one status, and counts the requests."""

    def __init__(self, status: int, detail: str) -> None:
        self.requests = 0
        self._status = status
        self._detail = detail
        app = web.Application()
        app.router.add_get("/policy", self._answer)
        self.server = TestServer(app)

    async def _answer(self, _request: web.Request) -> web.Response:
        self.requests += 1
        return web.json_response({"detail": self._detail}, status=self._status)


async def _fetch(status: int, detail: str) -> tuple[int, HTTPException | ValueError, CapturedLogs]:
    policy_server = _PolicyServer(status, detail)
    await policy_server.server.start_server()
    try:
        fetcher = PolicyFetcher(
            backend_url=str(policy_server.server.make_url("")).rstrip("/"),
            token="client-token",
        )
        # a 404 raises HTTPException; any other bad status, ValueError
        with capture_logs() as logs, pytest.raises((HTTPException, ValueError)) as raised:
            await fetcher.fetch_policy_bundle()
    finally:
        await policy_server.server.close()
    return policy_server.requests, raised.value, logs


@pytest.mark.asyncio
async def test_a_404_is_not_retried_and_names_a_missing_scope() -> None:
    requests, error, logs = await _fetch(404, "No such scope: s1")

    assert requests == 1
    assert isinstance(error, HTTPException)
    assert error.status_code == 404
    assert "scope" in error.detail
    warnings = [line for line in logs.text if "| WARNING" in line]
    assert any("scope" in line and "policy repo" in line for line in warnings), warnings


@pytest.mark.asyncio
async def test_a_503_is_still_retried() -> None:
    requests, _error, _ = await _fetch(503, "policy repo is not ready")

    assert requests == ATTEMPTS
