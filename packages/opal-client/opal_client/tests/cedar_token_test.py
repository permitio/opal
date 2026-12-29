"""The inline Cedar agent gets its token in its environment, not its argv.

A process's command line can be read by every user of the host (``ps``,
``/proc/<pid>/cmdline``). With ``"authentication": "token"`` the client
starts cedar-agent with ``CEDAR_AGENT_AUTHENTICATION`` set to the token,
which cedar-agent reads, and no ``-a <token>`` argument.
"""

import asyncio
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
from opal_client.config import opal_client_config
from opal_client.engine import runner as engine_runner
from opal_client.engine.options import CedarServerOptions
from opal_client.engine.runner import CedarRunner, _EngineExitError
from tenacity import stop_after_attempt

TOKEN = "cedar-token-for-tests"


def _recording_agent(tmp_path: Path) -> Path:
    """An executable that writes its arguments and environment, then exits."""
    script = tmp_path / "cedar-agent.sh"
    script.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$@" > "{tmp_path / "argv.txt"}"\n'
        f'env > "{tmp_path / "env.txt"}"\n'
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


async def _run_once(runner: CedarRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    async def healthy() -> bool:
        return True

    async def no_callbacks() -> None:
        return None

    # The runner's clock stands still: the agent ends however slowly the host started it.
    monkeypatch.setattr(engine_runner, "time", SimpleNamespace(monotonic=lambda: 0.0))
    runner.health_check = healthy
    runner.check_started_engine = no_callbacks
    runner._run_start_callbacks = no_callbacks
    run_once = runner._run_process_until_terminated.retry_with(
        stop=stop_after_attempt(1), reraise=True
    )
    with pytest.raises(_EngineExitError) as ended:
        await run_once(runner)
    assert ended.value.args == (0,)
    await asyncio.wait_for(runner._engine_ready.wait(), timeout=30)


@pytest.mark.asyncio
async def test_the_token_is_passed_in_the_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        opal_client_config, "INLINE_CEDAR_EXEC_PATH", str(_recording_agent(tmp_path))
    )
    options = CedarServerOptions(
        authentication="token", authentication_token=TOKEN, addr="127.0.0.1:8180"
    )

    await _run_once(CedarRunner(options=options), monkeypatch)

    argv = (tmp_path / "argv.txt").read_text().splitlines()
    env = (tmp_path / "env.txt").read_text().splitlines()
    assert argv == ["--addr", "127.0.0.1", "--port", "8180"]
    assert TOKEN not in (tmp_path / "argv.txt").read_text()
    assert f"CEDAR_AGENT_AUTHENTICATION={TOKEN}" in env


@pytest.mark.asyncio
async def test_without_a_token_nothing_is_set(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        opal_client_config, "INLINE_CEDAR_EXEC_PATH", str(_recording_agent(tmp_path))
    )
    monkeypatch.delenv("CEDAR_AGENT_AUTHENTICATION", raising=False)

    await _run_once(CedarRunner(options=CedarServerOptions(addr="127.0.0.1:8180")), monkeypatch)

    env = (tmp_path / "env.txt").read_text()
    assert "CEDAR_AGENT_AUTHENTICATION" not in env
