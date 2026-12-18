"""What the inline policy engine inherits and how its listener is reported.

The inline engine (OPA or the Cedar agent) runs with the client's
environment minus every OPAL_* variable and every variable whose name looks
like a secret's (ending in KEY, TOKEN, SECRET, PASSWORD, CREDENTIALS and
the like), so OPA's runtime environment (``opa.runtime().env``) holds none
of OPAL's settings and no such credential. A name listed in
OPAL_INLINE_ENGINE_ENV_PASSTHROUGH reaches the engine anyway.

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
    "AWS_ACCESS_KEY_ID": "access-key-id",
    "AWS_WEB_IDENTITY_TOKEN_FILE": "/var/run/token-file-path",
    "KEYCLOAK_URL": "https://keycloak.example",
    "TOKENIZERS_PARALLELISM": "false",
    "KEY_ROTATION_DAYS": "30",
    "GIT_ASKPASS": "/usr/bin/askpass",
    "PLAIN_SERVICE_URL": "https://svc.example/path",
    "CONTACT": "ops@example.com",
}
# OPA needs these to reach its services; their credentials stay visible to it
PROXIES_KEPT = {
    "HTTP_PROXY": "http://proxy-user:proxy-pass@proxy.example:3128",
    "https_proxy": "http://proxy-user:proxy-pass@proxy.example:3128",
}
DROPPED = {
    "OPAL_CLIENT_TOKEN": "client-token-value",
    "OPAL_POLICY_STORE_AUTH_TOKEN": "store-token-value",
    "OPAL_POLICY_STORE_AUTH_OAUTH_CLIENT_SECRET": "oauth-secret-value",
    "OPAL_SETTING_ADDED_LATER": "any-value",
    "PDP_API_KEY": "pdp-api-key-value",
    "AWS_SECRET_ACCESS_KEY": "aws-secret-value",
    "AWS_SESSION_TOKEN": "aws-session-token-value",
    "DB_PASSWORD": "db-password-value",
    "SERVICE_PASSWD": "service-passwd-value",
    "SIGNING_PASSPHRASE": "passphrase-value",
    "WEBHOOK_SECRET": "webhook-secret-value",
    "VAULT_SECRETS": "vault-secrets-value",
    "CLOUD_CREDENTIALS": "credentials-value",
    "SERVICE_CREDENTIAL": "credential-value",
    "DD_APIKEY": "dd-apikey-value",
    "github_token": "lowercase-token-value",
    "TOKEN": "bare-token-value",
    "DATABASE_URL": "postgres://db-user:db-password@db.example/opal",
    "REDIS_URI": "redis://redis.example:6379/0",
    "REDIS_URL": "redis://redis.example:6379/1",
    "SENTRY_DSN": "https://sentry-key@sentry.example/1",
    "GITHUB_PAT": "pat-value",
    "REGISTRY_AUTH": "auth-value",
    "SMTP_PASS": "pass-value",
    "DB_PWD": "pwd-value",
    "SIGNING_KEYS": "keys-value",
    "REFRESH_TOKENS": "tokens-value",
    "TLS_KEY_PEM": "pem-value",
    "APP_SECRET_VALUE": "secret-value-value",
    "UPSTREAM": "https://upstream-user:upstream-password@upstream.example/x",
    "HOOK": "see https://hook-token@hooks.example/notify",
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
async def test_the_engine_gets_no_opal_or_secret_variables(
    monkeypatch, tmp_path, runner_factory, exec_path_setting
):
    for name, value in {**KEPT, **PROXIES_KEPT, **DROPPED}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(
        opal_client_config, "INLINE_ENGINE_ENV_PASSTHROUGH", [], raising=False
    )
    monkeypatch.setattr(
        opal_client_config, exec_path_setting, str(_env_dumping_engine(tmp_path))
    )

    await _run_engine_once(runner_factory())

    engine_env = _read_env(tmp_path / "env.txt")
    assert not [name for name in engine_env if name.startswith("OPAL_")]
    for value in DROPPED.values():
        assert value not in (tmp_path / "env.txt").read_text()
    for name, value in {**KEPT, **PROXIES_KEPT}.items():
        assert engine_env[name] == value
    for name in DROPPED:
        assert name not in engine_env
    assert engine_env["PATH"] == os.environ["PATH"]
    assert os.environ["OPAL_CLIENT_TOKEN"] == DROPPED["OPAL_CLIENT_TOKEN"]


@pytest.mark.asyncio
async def test_listed_names_reach_the_engine_anyway(monkeypatch, tmp_path):
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-secret-value")
    monkeypatch.setenv("PDP_API_KEY", "pdp-api-key-value")
    monkeypatch.setenv("OPAL_FOR_THE_ENGINE", "opal-value")
    monkeypatch.setattr(
        opal_client_config,
        "INLINE_ENGINE_ENV_PASSTHROUGH",
        ["AWS_SECRET_ACCESS_KEY", "OPAL_FOR_THE_ENGINE"],
        raising=False,
    )
    monkeypatch.setattr(
        opal_client_config, "INLINE_OPA_EXEC_PATH", str(_env_dumping_engine(tmp_path))
    )

    with capture_logs() as logs:
        await _run_engine_once(OpaRunner(options=OpaServerOptions()))

    engine_env = _read_env(tmp_path / "env.txt")
    assert engine_env["AWS_SECRET_ACCESS_KEY"] == "aws-secret-value"
    assert engine_env["OPAL_FOR_THE_ENGINE"] == "opal-value"
    assert "PDP_API_KEY" not in engine_env
    withheld = [
        line for line in logs.text if "OPAL_INLINE_ENGINE_ENV_PASSTHROUGH" in line
    ]
    assert len(withheld) == 1
    assert "PDP_API_KEY" in withheld[0]
    assert "pdp-api-key-value" not in logs.combined


def test_nothing_passes_through_by_default():
    assert opal_client_config.INLINE_ENGINE_ENV_PASSTHROUGH == []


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
