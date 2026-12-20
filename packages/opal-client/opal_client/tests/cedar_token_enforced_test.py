"""The client checks that the inline Cedar agent enforces its token.

With ``"authentication": "token"`` the client gives cedar-agent its token in
CEDAR_AGENT_AUTHENTICATION. An agent that does not apply it (older than
0.1.4, or one that dropped its CEDAR_AGENT_* variables because one did not
parse) would serve anyone. Once the agent reports healthy, the client sends
one request without the token; unless it is refused (401 or 403), the client
logs an ERROR that names the cause, stops the agent and does not start
anything that depends on it. An agent that refuses the request starts as
before. When the request gets no answer, the client sends another one, and
starts nothing until one is answered.

The agent here is a fake: a small HTTP server that answers like cedar-agent,
enforcing the token from its environment or ignoring it. It can leave the first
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
        elif token and self.headers.get("Authorization") != "Bearer " + token:
            status = 401
        else:
            status = 200
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


HTTPServer(("127.0.0.1", port), Handler).serve_forever()
"""


@pytest.fixture
def fake_agent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[..., CedarRunner]:
    def install(*, ignores_token: bool, unanswered: int = 0) -> CedarRunner:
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
        monkeypatch.setenv("CEDAR_AGENT_LOG_LEVEL", "not-a-level")
        options = CedarServerOptions(
            authentication="token",
            authentication_token=TOKEN,
            addr=f"127.0.0.1:{port}",
        )
        return CedarRunner(options=options)

    return install


async def _run(runner: CedarRunner) -> bool:
    """Runs the agent as the client does; returns whether its dependents started."""
    started = asyncio.Event()

    async def dependent_tasks() -> None:
        started.set()

    runner.register_process_initial_start_callbacks([dependent_tasks])
    async with runner:
        # shielded: cancelling a wait on the run task would cancel the run task
        done = asyncio.ensure_future(asyncio.shield(runner.wait_until_done()))
        dependents = asyncio.ensure_future(started.wait())
        await asyncio.wait({done, dependents}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
        for task in (done, dependents):
            task.cancel()
    return started.is_set()


async def _stops_answering(url: str) -> bool:
    """Whether the agent's port refuses connections within two seconds."""
    for _ in range(20):
        try:
            async with aiohttp.ClientSession() as session, session.get(f"{url}/v1/"):
                pass
        except aiohttp.ClientConnectionError:
            return True
        await asyncio.sleep(0.1)
    return False


@pytest.mark.parametrize("unanswered", [0, 2])
@pytest.mark.asyncio
async def test_an_agent_that_ignores_its_token_is_stopped(
    fake_agent: Callable[..., CedarRunner], unanswered: int
) -> None:
    runner = fake_agent(ignores_token=True, unanswered=unanswered)

    with capture_logs() as logs:
        started = await asyncio.wait_for(_run(runner), timeout=20)

    assert started is False
    assert await _stops_answering(opal_client_config.POLICY_STORE_URL)
    errors = [line for line in logs.text if "ERROR" in line and "token" in line]
    assert len(errors) == 1
    assert "CEDAR_AGENT_AUTHENTICATION" in errors[0]
    assert "CEDAR_AGENT_LOG_LEVEL" in errors[0]
    assert TOKEN not in logs.combined


@pytest.mark.parametrize("unanswered", [0, 2])
@pytest.mark.asyncio
async def test_an_agent_that_enforces_its_token_starts(
    fake_agent: Callable[..., CedarRunner], unanswered: int
) -> None:
    runner = fake_agent(ignores_token=False, unanswered=unanswered)

    with capture_logs() as logs:
        started = await asyncio.wait_for(_run(runner), timeout=20)

    assert started is True
    assert not [line for line in logs.text if "ERROR" in line]
