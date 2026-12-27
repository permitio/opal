"""The client and the inline Cedar agent use the same token, and the agent enforces it.

With ``"authentication": "token"`` the client gives cedar-agent its token in
CEDAR_AGENT_AUTHENTICATION. An agent that does not apply it (older than
0.1.4, or up to 0.2.2 when another CEDAR_AGENT_* variable does not parse)
would serve anyone. Once the agent reports healthy, the client sends
one request without the token; unless it is refused (401 or 403), the client
logs an ERROR that names the cause, stops the agent and does not start
anything that depends on it. An agent that refuses the request starts as
before. When the request gets no answer, the client sends another one, and
starts nothing until one is answered.

The agent here is a fake: a small HTTP server that answers like cedar-agent,
enforcing the token from its environment or ignoring it. cedar-agent compares
the whole Authorization header with its token, and so does the fake: a
``Bearer`` before the token is refused. It can leave the first
requests that need the token without an answer.
"""

import asyncio
import stat
import sys
from collections.abc import Callable
from pathlib import Path

import aiohttp
import pytest
from opal_client.config import opal_client_config
from opal_client.engine.options import CedarServerOptions
from opal_client.engine.runner import CedarRunner
from opal_client.policy_store.cedar_client import CedarClient
from opal_client.policy_store.schemas import PolicyStoreAuth
from opal_common.tests.keyless_start import free_port
from opal_common.tests.redaction_fixtures import capture_logs

TOKEN = "cedar-token-for-tests"

FAKE_AGENT = """#!{python}
import os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer

port = int(sys.argv[sys.argv.index("--port") + 1])
token = None if {ignores_token} else os.environ.get("CEDAR_AGENT_AUTHENTICATION")
unanswered = {unanswered}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        global unanswered
        if self.path != "/v1/" and unanswered:
            unanswered -= 1
            self.close_connection = True
            return
        if self.path == "/v1/":
            status = 200
        elif token and self.headers.get("Authorization") != token:
            status = 401
        else:
            status = 200
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_PUT(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.do_GET()

    def log_message(self, *args):
        pass


HTTPServer(("127.0.0.1", port), Handler).serve_forever()
"""


@pytest.fixture
def fake_agent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[..., CedarRunner]:
    def install(*, ignores_token: bool, unanswered: int = 0, token: str = TOKEN) -> CedarRunner:
        script = tmp_path / "cedar-agent"
        script.write_text(
            FAKE_AGENT.format(
                python=sys.executable, ignores_token=ignores_token, unanswered=unanswered
            )
        )
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        port = free_port()
        monkeypatch.setattr(opal_client_config, "INLINE_CEDAR_EXEC_PATH", str(script))
        monkeypatch.setattr(opal_client_config, "POLICY_STORE_URL", f"http://127.0.0.1:{port}")
        options = CedarServerOptions(
            authentication="token",
            authentication_token=token,
            addr=f"127.0.0.1:{port}",
        )
        return CedarRunner(options=options)

    return install


async def _run(runner: CedarRunner) -> bool:
    """Runs the agent as the client does until its dependents start or the runner ends.

    Returns:
        Whether the dependents started.
    """
    started = asyncio.Event()

    async def dependent_tasks() -> None:
        started.set()

    runner.register_process_initial_start_callbacks([dependent_tasks])
    async with runner:
        # shielded: cancelling a wait on the run task would cancel the run task
        done = asyncio.ensure_future(asyncio.shield(runner.wait_until_done()))
        dependents = asyncio.ensure_future(started.wait())
        await asyncio.wait({done, dependents}, return_when=asyncio.FIRST_COMPLETED)
        for task in (done, dependents):
            task.cancel()
    return started.is_set()


async def _refuses_connections(url: str) -> bool:
    """Whether the agent's port refuses connections: the runner ends once its agent has."""
    try:
        async with aiohttp.ClientSession() as session, session.get(f"{url}/v1/"):
            pass
    except aiohttp.ClientConnectionError:
        return True
    return False


@pytest.mark.parametrize("unanswered", [0, 2])
@pytest.mark.asyncio
async def test_an_agent_that_ignores_its_token_is_stopped(
    fake_agent: Callable[..., CedarRunner], unanswered: int
) -> None:
    runner = fake_agent(ignores_token=True, unanswered=unanswered)

    with capture_logs() as logs:
        started = await asyncio.wait_for(_run(runner), timeout=30)

    assert started is False
    assert await _refuses_connections(opal_client_config.POLICY_STORE_URL)
    errors = [line for line in logs.text if "ERROR" in line and "token" in line]
    assert len(errors) == 1
    assert "CEDAR_AGENT_AUTHENTICATION" in errors[0]
    # both causes: an agent too old to read the variable, and one that drops it
    assert "from 0.1.4 on" in errors[0]
    assert "up to 0.2.2" in errors[0]
    assert "CEDAR_AGENT_* variable when one of them does not parse" in errors[0]
    assert TOKEN not in logs.combined


@pytest.mark.parametrize("unanswered", [0, 2])
@pytest.mark.asyncio
async def test_an_agent_that_enforces_its_token_starts(
    fake_agent: Callable[..., CedarRunner], unanswered: int
) -> None:
    runner = fake_agent(ignores_token=False, unanswered=unanswered)

    with capture_logs() as logs:
        started = await asyncio.wait_for(_run(runner), timeout=30)

    assert started is True
    assert not [line for line in logs.text if "ERROR" in line]


@pytest.mark.parametrize("token", [TOKEN, f"Bearer {TOKEN}"], ids=["plain", "with-a-scheme"])
@pytest.mark.asyncio
async def test_the_client_writes_to_an_agent_that_has_the_same_token(
    fake_agent: Callable[..., CedarRunner], token: str
) -> None:
    async with fake_agent(ignores_token=False, token=token):
        client = CedarClient(cedar_auth_token=token, auth_type=PolicyStoreAuth.TOKEN)

        policy = await client.set_policy("a.cedar", "permit(principal, action, resource);")
        data = await client.set_policy_data([])

    assert policy is not None
    assert (policy.status_code, data.status_code) == (200, 200)
