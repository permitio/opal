"""What the inline policy engine inherits and how its listener is reported.

The inline engine (OPA or the Cedar agent) runs with the client's
environment minus every OPAL_* variable, so OPA's runtime environment
(``opa.runtime().env``) holds none of OPAL's settings or secrets.

The listening address is not changed: other containers may query the
engine there. When it listens beyond loopback and does not check who
calls it, the client logs a WARNING at startup that says how to bind it
to loopback or turn on the engine's token check.
"""

import asyncio
import os
import stat
from pathlib import Path

import pytest
from opal_client.config import opal_client_config
from opal_client.engine.options import CedarServerOptions, OpaServerOptions
from opal_client.engine.runner import CedarRunner, OpaRunner
from opal_common.tests.redaction_fixtures import capture_logs
from tenacity import stop_after_attempt

KEPT = {
    "GOMAXPROCS": "2",
    "HTTPS_PROXY": "http://proxy.example:3128",
    "PDP_OPA_REBAC_LINKED_USERS_CACHE_SIZE": "1000",
    "MY_OPA_CONFIG_VALUE": "kept",
}
DROPPED = {
    "OPAL_CLIENT_TOKEN": "client-token-value",
    "OPAL_POLICY_STORE_AUTH_TOKEN": "store-token-value",
    "OPAL_POLICY_STORE_AUTH_OAUTH_CLIENT_SECRET": "oauth-secret-value",
    "OPAL_SETTING_ADDED_LATER": "any-value",
}


def _env_dumping_engine(tmp_path: Path) -> Path:
    """An executable that writes its environment to a file and exits."""
    script = tmp_path / "engine.sh"
    script.write_text(f'#!/bin/sh\nenv > "{tmp_path / "env.txt"}"\n')
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def _read_env(path: Path) -> dict:
    env = {}
    for line in path.read_text().splitlines():
        name, sep, value = line.partition("=")
        if sep:
            env[name] = value
    return env


async def _run_engine_once(runner) -> None:
    async def healthy() -> bool:
        return True

    async def no_callbacks() -> None:
        return None

    runner.health_check = healthy
    runner._run_start_callbacks = no_callbacks
    run_once = runner._run_process_until_terminated.retry_with(
        stop=stop_after_attempt(1), reraise=True
    )
    assert await run_once(runner) == 0
    await asyncio.wait_for(runner._engine_ready.wait(), timeout=5)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "runner_factory, exec_path_setting",
    [
        (lambda: OpaRunner(options=OpaServerOptions()), "INLINE_OPA_EXEC_PATH"),
        (lambda: CedarRunner(options=CedarServerOptions()), "INLINE_CEDAR_EXEC_PATH"),
    ],
    ids=["opa", "cedar"],
)
async def test_the_engine_gets_no_opal_variables(
    monkeypatch, tmp_path, runner_factory, exec_path_setting
):
    for name, value in {**KEPT, **DROPPED}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(
        opal_client_config, exec_path_setting, str(_env_dumping_engine(tmp_path))
    )

    await _run_engine_once(runner_factory())

    engine_env = _read_env(tmp_path / "env.txt")
    assert not [name for name in engine_env if name.startswith("OPAL_")]
    for value in DROPPED.values():
        assert value not in (tmp_path / "env.txt").read_text()
    for name, value in KEPT.items():
        assert engine_env[name] == value
    assert engine_env["PATH"] == os.environ["PATH"]
    assert os.environ["OPAL_CLIENT_TOKEN"] == DROPPED["OPAL_CLIENT_TOKEN"]


EXPOSURE_WARNING = "accepts requests from anyone who can reach it"


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"addr": ":8181"},
        {"addr": "0.0.0.0:8181"},
        {"addr": "10.0.0.5:8181"},
        {"addr": "[::]:8181"},
        {"addr": "opa.internal:8181"},
        {"addr": "https://0.0.0.0:8181"},
        {"authentication": "token"},
    ],
    ids=[
        "default",
        "port-only",
        "all-ipv4",
        "private-ip",
        "all-ipv6",
        "host-name",
        "https-all",
        "token-without-authorization",
    ],
)
def test_opa_reachable_beyond_loopback_without_a_check_logs_a_warning(options):
    with capture_logs() as logs:
        OpaRunner(options=OpaServerOptions(**options))

    warnings = [line for line in logs.text if EXPOSURE_WARNING in line]
    assert len(warnings) == 1
    assert "WARNING" in warnings[0]
    assert "OPAL_INLINE_OPA_CONFIG" in warnings[0]
    assert "127.0.0.1:8181" in warnings[0]
    assert '"authorization": "basic"' in warnings[0]


@pytest.mark.parametrize(
    "options",
    [
        {"addr": "127.0.0.1:8181"},
        {"addr": "127.0.0.2:8181"},
        {"addr": "localhost:8181"},
        {"addr": "[::1]:8181"},
        {"addr": "unix:///var/run/opa.sock"},
        {"authentication": "token", "authorization": "basic"},
        {"authorization": "basic"},
        {"authentication": "tls"},
    ],
    ids=[
        "loopback",
        "loopback-range",
        "localhost",
        "loopback-ipv6",
        "unix-socket",
        "token-with-authorization",
        "authorization",
        "client-certificates",
    ],
)
def test_opa_on_loopback_or_with_a_check_logs_no_warning(options):
    with capture_logs() as logs:
        OpaRunner(options=OpaServerOptions(**options))

    assert EXPOSURE_WARNING not in logs.combined


@pytest.mark.parametrize(
    "options, warns",
    [
        ({}, True),
        ({"addr": ":8180"}, True),
        ({"addr": "10.0.0.5:8180"}, True),
        ({"addr": "127.0.0.1:8180"}, False),
        ({"authentication": "token", "authentication_token": "t"}, False),
    ],
    ids=["default", "port-only", "private-ip", "loopback", "token"],
)
def test_cedar_reachable_beyond_loopback_without_a_token_logs_a_warning(options, warns):
    with capture_logs() as logs:
        CedarRunner(options=CedarServerOptions(**options))

    warnings = [line for line in logs.text if EXPOSURE_WARNING in line]
    assert len(warnings) == (1 if warns else 0)
    if warns:
        assert "OPAL_INLINE_CEDAR_CONFIG" in warnings[0]
