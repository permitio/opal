"""What the inline policy engine inherits and where it listens.

The inline engine (OPA or the Cedar agent) runs with the client's
environment minus every OPAL_* variable and every variable whose name looks
like a secret's (ending in KEY, TOKEN, SECRET, PASSWORD, _PW, WEBHOOK_URL,
CREDENTIALS, JWT, DSN, CONNECTION_STRING and the like, starting with
SECRET_, or AUTHORIZATION) or whose value holds a URL with a credential in
its userinfo or a parameter (the proxy variables aside), so OPA's runtime
environment (``opa.runtime().env``) holds none of OPAL's settings and no
such credential. A name listed in
OPAL_INLINE_ENGINE_ENV_PASSTHROUGH reaches the engine anyway.

The engine checks no caller by default, so it listens on 127.0.0.1 by
default (OPA on 8181, the Cedar agent on 8180): only processes on the
client's own host reach it. The client still reaches it at the default
OPAL_POLICY_STORE_URL, ``http://localhost:8181``, also where ``localhost``
resolves to ``::1`` first. ``addr`` in OPAL_INLINE_OPA_CONFIG or
OPAL_INLINE_CEDAR_CONFIG makes it listen elsewhere, such as
``0.0.0.0:8181`` for other containers. When it listens beyond loopback and
does not check who calls it, the client logs a WARNING at startup that says
how to bind it to loopback or turn on the engine's token check.
"""

import asyncio
import contextlib
import ipaddress
import json
import os
import re
import socket
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any, Literal

import pytest
from click.testing import CliRunner
from opal_client.config import OpalClientConfig, opal_client_config
from opal_client.engine.options import CedarServerOptions, OpaServerOptions
from opal_client.engine.runner import (
    _SECRET_NAME_ENDINGS,
    _SECRET_NAME_PREFIX,
    _SECRET_NAME_SUFFIXES,
    _SECRET_NAME_WORDS,
    _SECRET_NAMES,
    CedarRunner,
    OpaRunner,
    PolicyEngineRunner,
    _EngineExitError,
    engine_environment,
)
from opal_client.policy_store.opa_client import OpaClient
from opal_client.tests.opa_argv_real_binary_test import OPA_BINARY, requires_opa
from opal_common.confi.confi import UnreadableSettingError
from opal_common.tests.keyless_start import free_port
from opal_common.tests.redaction_fixtures import capture_logs
from tenacity import stop_after_attempt

type _AddressInfo = list[
    tuple[Literal[socket.AddressFamily.AF_INET], socket.SocketKind, int, str, tuple[str, int]]
    | tuple[
        Literal[socket.AddressFamily.AF_INET6],
        socket.SocketKind,
        int,
        str,
        tuple[str, int, int, int] | tuple[int, bytes],
    ]
]

_DOCS = Path(__file__).resolve().parents[4] / "documentation" / "docs" / "getting-started"

#: The address that means every interface, as the expected value of a test.
EVERY_INTERFACE = "0.0.0.0"  # noqa: S104  # an expected argument, not a socket bound here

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
    "SEARCH_URL": "https://search.example/q?page=2&lang=en",
    "CONTACT": "ops@example.com",
    "HOME": "/home/opal",
    "PGPASSFILE": "/home/opal/.pgpass",
    "COMPASS_HOST": "compass.example",
    "JWT_ISSUER": "https://issuer.example",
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
    "MONGO_URI": "mongodb://mongo-user:mongo/pass@db.example:27017/x",
    "FEED_URL": "https://api.example/feed?token=feed-token-value",
    "BLOB_SAS_URL": "https://acct.blob.example/c?sv=2020&sig=sas-sig-value",
    "PGPASSWORD": "pgpassword-value",
    "SECRET_KEY_BASE": "secret-key-base-value",
    "LDAP_BIND_PW": "ldap-bind-pw-value",
    "AUTHORIZATION": "Bearer authorization-value",
    "SLACK_WEBHOOK_URL": "https://hooks.example/services/webhook-path-value",
    "AZURE_STORAGE_CONNECTION_STRING": "AccountName=acct;AccountKey=account-key-value",
    "SERVICE_JWT": "service-jwt-value",
    "JWT": "bare-jwt-value",
    "PG_DSN": "host=db.example password=pg-dsn-password-value",
    "REDIS_PASSWORDS": "redis-passwords-value",
}


def _env_dumping_engine(tmp_path: Path) -> Path:
    """An executable that writes its environment to a file and exits."""
    script = tmp_path / "engine.sh"
    script.write_text(f'#!/bin/sh\nenv > "{tmp_path / "env.txt"}"\n')
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def _read_env(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for line in path.read_text().splitlines():
        name, sep, value = line.partition("=")
        if sep:
            env[name] = value
    return env


async def _run_engine_once(runner: PolicyEngineRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    async def healthy() -> bool:
        return True

    async def no_callbacks() -> None:
        return None

    # The engine's exit is an error however long its run took.
    monkeypatch.setattr("opal_client.engine.runner._LONGEST_RESTART_WAIT_SECONDS", 3600)
    runner.health_check = healthy
    runner._run_start_callbacks = no_callbacks
    run_once = runner._run_process_until_terminated.retry_with(
        stop=stop_after_attempt(1), reraise=True
    )
    with pytest.raises(_EngineExitError) as ended:
        await run_once(runner)
    assert ended.value.args == (0,)
    await asyncio.wait_for(runner._engine_ready.wait(), timeout=30)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("runner_factory", "exec_path_setting"),
    [
        (lambda: OpaRunner(options=OpaServerOptions()), "INLINE_OPA_EXEC_PATH"),
        (lambda: CedarRunner(options=CedarServerOptions()), "INLINE_CEDAR_EXEC_PATH"),
    ],
    ids=["opa", "cedar"],
)
async def test_the_engine_gets_no_opal_or_secret_variables(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    runner_factory: Callable[[], PolicyEngineRunner],
    exec_path_setting: str,
) -> None:
    for name, value in {**KEPT, **PROXIES_KEPT, **DROPPED}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(opal_client_config, "INLINE_ENGINE_ENV_PASSTHROUGH", [], raising=False)
    monkeypatch.setattr(opal_client_config, exec_path_setting, str(_env_dumping_engine(tmp_path)))

    await _run_engine_once(runner_factory(), monkeypatch)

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


def test_options_given_to_the_workers_do_not_reach_the_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``run`` puts the command line's options in the environment, for the workers it starts."""
    monkeypatch.setattr(os, "environ", dict(os.environ))
    settings = OpalClientConfig(prefix="OPAL_")
    options = ["--client-token", "token-option", "--policy-store-auth-token", "store-option"]
    result = CliRunner().invoke(settings.get_cli_object(), options)
    assert result.exit_code == 0, result.output
    before = engine_environment()

    settings.export_options()

    assert os.environ["OPAL_CLIENT_TOKEN"] == "token-option"
    assert engine_environment() == before


@pytest.mark.asyncio
async def test_listed_names_reach_the_engine_anyway(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-secret-value")
    monkeypatch.setenv("PGPASSWORD", "pgpassword-value")
    monkeypatch.setenv("PDP_API_KEY", "pdp-api-key-value")
    monkeypatch.setenv("SECRET_KEY_BASE", "secret-key-base-value")
    monkeypatch.setenv("OPAL_FOR_THE_ENGINE", "opal-value")
    monkeypatch.setattr(
        opal_client_config,
        "INLINE_ENGINE_ENV_PASSTHROUGH",
        ["AWS_SECRET_ACCESS_KEY", "PGPASSWORD", "OPAL_FOR_THE_ENGINE"],
        raising=False,
    )
    monkeypatch.setattr(
        opal_client_config, "INLINE_OPA_EXEC_PATH", str(_env_dumping_engine(tmp_path))
    )

    with capture_logs() as logs:
        await _run_engine_once(OpaRunner(options=OpaServerOptions()), monkeypatch)

    engine_env = _read_env(tmp_path / "env.txt")
    assert engine_env["AWS_SECRET_ACCESS_KEY"] == "aws-secret-value"
    assert engine_env["PGPASSWORD"] == "pgpassword-value"
    assert engine_env["OPAL_FOR_THE_ENGINE"] == "opal-value"
    assert "PDP_API_KEY" not in engine_env
    assert "SECRET_KEY_BASE" not in engine_env
    withheld = [line for line in logs.text if "OPAL_INLINE_ENGINE_ENV_PASSTHROUGH" in line]
    assert len(withheld) == 1
    assert "PDP_API_KEY" in withheld[0]
    assert "SECRET_KEY_BASE" in withheld[0]
    assert "pdp-api-key-value" not in logs.combined
    assert "secret-key-base-value" not in logs.combined


def test_nothing_passes_through_by_default() -> None:
    assert opal_client_config.INLINE_ENGINE_ENV_PASSTHROUGH == []


def _section(page: Path, start: str, end: str) -> str:
    text = page.read_text()
    begin = text.index(start)
    return text[begin : text.index(end, begin)]


@pytest.mark.parametrize("text", ["setting", "reference", "runner-parameters"])
def test_the_docs_name_every_kind_of_variable_that_is_withheld(text: str) -> None:
    described = {
        "setting": lambda: opal_client_config.entries["INLINE_ENGINE_ENV_PASSTHROUGH"].description,
        "reference": lambda: _section(
            _DOCS / "configuration.mdx",
            "#### OPAL_INLINE_ENGINE_ENV_PASSTHROUGH\n",
            "\n#### OPAL_INLINE_CEDAR_CONFIG\n",
        ),
        "runner-parameters": lambda: _section(
            _DOCS / "running-opal" / "run-opal-client" / "opa-runner-parameters.mdx",
            "A variable looks like a credential, case aside, when:",
            "If OPA needs a withheld variable",
        ),
    }[text]()
    names = [
        *_SECRET_NAME_WORDS,
        *_SECRET_NAME_ENDINGS,
        *(f"_{suffix}" for suffix in _SECRET_NAME_SUFFIXES),
        _SECRET_NAME_PREFIX,
        *sorted(_SECRET_NAMES),
        "?token=",
    ]

    assert described is not None
    missing = [
        name
        for name in names
        if not re.search(rf"(?<![A-Z_]){re.escape(name)}(?![A-Z_])", described)
    ]
    assert missing == []


def _client_config(monkeypatch: pytest.MonkeyPatch, **env: str) -> OpalClientConfig:
    """The client's settings as it loads them at start, from ``env`` alone."""
    for name in [name for name in os.environ if name.startswith("OPAL_")]:
        monkeypatch.delenv(name)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return OpalClientConfig(prefix="OPAL_")


def _opa_addr_arguments(options: OpaServerOptions) -> list[str]:
    return [arg for arg in OpaRunner(options=options).get_arguments() if arg.startswith("--addr")]


def test_inline_opa_listens_on_loopback_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _client_config(monkeypatch)

    assert _opa_addr_arguments(config.INLINE_OPA_CONFIG) == ["--addr=127.0.0.1:8181"]


def test_inline_cedar_listens_on_loopback_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _client_config(monkeypatch)

    arguments = CedarRunner(options=config.INLINE_CEDAR_CONFIG).get_arguments()

    assert arguments == ["--addr", "127.0.0.1", "--port", "8180"]


@pytest.mark.parametrize(
    "addr",
    ["0.0.0.0:8181", "10.0.0.5:9181", ":8181", "127.0.0.1:9181"],
)
def test_inline_opa_listens_on_the_configured_address(
    monkeypatch: pytest.MonkeyPatch, addr: str
) -> None:
    config = _client_config(monkeypatch, OPAL_INLINE_OPA_CONFIG=f'{{"addr": "{addr}"}}')

    assert _opa_addr_arguments(config.INLINE_OPA_CONFIG) == [f"--addr={addr}"]


@pytest.mark.parametrize(
    ("addr", "host", "port"),
    [
        ("0.0.0.0:8180", EVERY_INTERFACE, "8180"),
        ("10.0.0.5:9180", "10.0.0.5", "9180"),
        # a port alone means every interface, as it does for OPA
        (":8180", EVERY_INTERFACE, "8180"),
        ("127.0.0.1:9180", "127.0.0.1", "9180"),
    ],
)
def test_inline_cedar_listens_on_the_configured_address(
    monkeypatch: pytest.MonkeyPatch, addr: str, host: str, port: str
) -> None:
    config = _client_config(monkeypatch, OPAL_INLINE_CEDAR_CONFIG=f'{{"addr": "{addr}"}}')

    arguments = CedarRunner(options=config.INLINE_CEDAR_CONFIG).get_arguments()

    assert arguments == ["--addr", host, "--port", port]


def test_an_option_the_cedar_agent_does_not_have_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``files`` was such an option: it was taken, and the files were never loaded."""
    with pytest.raises(
        UnreadableSettingError, match=r"OPAL_INLINE_CEDAR_CONFIG .*: files \(extra_forbidden\)"
    ):
        _client_config(monkeypatch, OPAL_INLINE_CEDAR_CONFIG='{"files": ["policy.cedar"]}')


@pytest.mark.parametrize(
    "token",
    [{}, {"authentication_token": None}, {"authentication_token": ""}],
    ids=["left-out", "null", "empty"],
)
def test_a_cedar_agent_that_is_to_check_a_token_needs_one(
    monkeypatch: pytest.MonkeyPatch, token: dict[str, str | None]
) -> None:
    """Without one cedar-agent answers anyone, and with an empty one an empty Authorization."""
    options = json.dumps({"authentication": "token", **token})

    with pytest.raises(
        UnreadableSettingError, match=r"OPAL_INLINE_CEDAR_CONFIG .*: authentication_token \("
    ):
        _client_config(monkeypatch, OPAL_INLINE_CEDAR_CONFIG=options)


def _other_address() -> str | None:
    """This machine's IPv4 address on its default route, if it has one.

    Connecting a UDP socket sends nothing; it only picks the local address.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))  # TEST-NET-1 (RFC 5737)
        except OSError:
            return None
        address = str(probe.getsockname()[0])
    ip = ipaddress.ip_address(address)
    if ip.is_loopback or ip.is_unspecified:
        return None
    return address


def _health_status(host: str, port: int, timeout: float) -> int:
    """OPA's answer to GET /health.

    Raises the socket's error, unwrapped, when there is none (ConnectionRefusedError,
    TimeoutError...).
    """
    url = f"http://{host}:{port}/health"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return int(response.status)
    except urllib.error.URLError as e:
        if isinstance(e.reason, OSError):
            raise e.reason from e
        raise


@contextlib.contextmanager
def _real_opa(options: OpaServerOptions, port: int) -> Generator[None]:
    """Runs the real opa with the argv and the environment the client builds for ``options``.

    It runs on ``port`` instead of the configured one so that nothing else in the suite
    collides with it.

    Yields once OPA answers its health check on 127.0.0.1, which it does on
    every address it is given here.
    """
    (addr,) = _opa_addr_arguments(options)
    host = addr.removeprefix("--addr=").rpartition(":")[0]
    runner = OpaRunner(options=options)
    arguments = [f"--addr={host}:{port}" if arg == addr else arg for arg in runner.get_arguments()]
    assert OPA_BINARY is not None, "run only by tests marked requires_opa"
    with tempfile.TemporaryFile(mode="w+") as output:
        process = subprocess.Popen(
            [OPA_BINARY, *arguments],
            stdout=output,
            stderr=subprocess.STDOUT,
            env=runner.get_environment(),
        )
        try:
            deadline = time.monotonic() + 30
            while True:
                if process.poll() is not None:
                    output.seek(0)
                    pytest.fail(f"opa {arguments} exited: {output.read()}")
                try:
                    if _health_status("127.0.0.1", port, timeout=1) == 200:
                        break
                except OSError:
                    pass
                if time.monotonic() > deadline:
                    pytest.fail(f"opa {arguments} did not answer on 127.0.0.1:{port}")
                time.sleep(0.1)
            yield
        finally:
            process.kill()
            process.wait()


@requires_opa
@pytest.mark.parametrize(
    ("options", "answered"),
    [
        (OpaServerOptions.model_validate({}), False),
        (OpaServerOptions(addr="0.0.0.0:8181"), True),
    ],
    ids=["default", "all-interfaces"],
)
def test_real_opa_on_the_machines_other_address(
    options: OpaServerOptions, *, answered: bool
) -> None:
    """By default a request to the machine's own non-loopback address is refused.

    With the opt-out OPA answers it, which shows that the probe can tell the two apart.
    """
    other = _other_address()
    if other is None:
        pytest.skip("this machine has no IPv4 address besides loopback")
    port = free_port()

    with _real_opa(options, port):
        if not answered:
            with pytest.raises(ConnectionRefusedError):
                _health_status(other, port, timeout=30)
            return
        try:
            status = _health_status(other, port, timeout=30)
        except (TimeoutError, ConnectionResetError) as e:
            if isinstance(e, ConnectionResetError) and sys.platform != "darwin":
                raise
            pytest.skip(
                f"a request to {other}:{port} got no answer ({e!r}): a host firewall "
                "drops it, or macOS's application firewall closes it, so this machine "
                "cannot show that OPA answers there"
            )

    assert status == 200


@requires_opa
@pytest.mark.asyncio
async def test_the_client_reaches_the_default_engine_where_localhost_is_ipv6_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OPA on 127.0.0.1 does not listen on ::1.

    With the default OPAL_POLICY_STORE_URL, http://localhost:<port>, the client tries the
    next address ``localhost`` resolves to and reaches OPA there.
    """
    port = free_port()
    resolve = socket.getaddrinfo
    resolved: list[bytes | str | None] = []

    def localhost_ipv6_first(host: bytes | str | None, *args: Any, **kwargs: Any) -> _AddressInfo:
        if host != "localhost":
            return resolve(host, *args, **kwargs)
        resolved.append(host)
        return [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", port, 0, 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port)),
        ]

    monkeypatch.setattr(opal_client_config, "POLICY_STORE_URL", f"http://localhost:{port}")

    with _real_opa(OpaServerOptions.model_validate({}), port):
        with pytest.raises(OSError, match=r"\[Errno \d+\]"):
            socket.create_connection(("::1", port), timeout=30).close()
        monkeypatch.setattr(socket, "getaddrinfo", localhost_ipv6_first)

        healthy = await OpaRunner().health_check()
        store = OpaClient()
        await store.set_policy_data({"reached": True}, path="/from_the_client")
        data = await store.get_data("/from_the_client")

    assert healthy
    assert data == {"reached": True}
    assert resolved


EXPOSURE_WARNING = "accepts requests from anyone who can reach it"
_TLS_FILES = {"tls_cert_file": "/tls/opa.crt", "tls_private_key_file": "/tls/opa.key"}


@pytest.mark.parametrize(
    "options",
    [
        {"addr": ":8181"},
        {"addr": "0.0.0.0:8181"},
        {"addr": "10.0.0.5:8181"},
        {"addr": "[::]:8181"},
        {"addr": "opa.internal:8181"},
        {"addr": "https://0.0.0.0:8181"},
        {"addr": "0.0.0.0:8181", "authentication": "token"},
        {"addr": "0.0.0.0:8181", "authentication": "tls"},
        {"addr": "http://0.0.0.0:8181", "authentication": "tls", **_TLS_FILES},
        {"addr": "127.0.0.1:9181,0.0.0.0:8181"},
        {"addr": "https://0.0.0.0:443,http://:8181", "authentication": "tls", **_TLS_FILES},
    ],
    ids=[
        "port-only",
        "all-ipv4",
        "private-ip",
        "all-ipv6",
        "host-name",
        "https-all",
        "token-without-authorization",
        "client-certificates-without-tls",
        "client-certificates-on-plain-http",
        "one-of-several",
        "plain-http-besides-client-certificates",
    ],
)
def test_opa_reachable_beyond_loopback_without_a_check_logs_a_warning(
    options: dict[str, str],
) -> None:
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
        {},
        {"addr": "127.0.0.1:8181"},
        {"addr": "127.0.0.2:8181"},
        {"addr": "localhost:8181"},
        {"addr": "[::1]:8181"},
        {"addr": "unix:///var/run/opa.sock"},
        {"addr": "0.0.0.0:8181", "authentication": "token", "authorization": "basic"},
        {"addr": "0.0.0.0:8181", "authorization": "basic"},
        {"addr": "0.0.0.0:8181", "authentication": "tls", **_TLS_FILES},
        {"addr": "127.0.0.1:8181,unix:///var/run/opa.sock"},
    ],
    ids=[
        "default",
        "loopback",
        "loopback-range",
        "localhost",
        "loopback-ipv6",
        "unix-socket",
        "token-with-authorization",
        "authorization",
        "client-certificates",
        "several-local",
    ],
)
def test_opa_on_loopback_or_with_a_check_logs_no_warning(options: dict[str, str]) -> None:
    with capture_logs() as logs:
        OpaRunner(options=OpaServerOptions(**options))

    assert EXPOSURE_WARNING not in logs.combined


@pytest.mark.parametrize(
    ("options", "warns"),
    [
        ({}, False),
        ({"addr": ":8180"}, True),
        ({"addr": "0.0.0.0:8180"}, True),
        ({"addr": "10.0.0.5:8180"}, True),
        ({"addr": "127.0.0.1:8180"}, False),
        (
            {
                "addr": "0.0.0.0:8180",
                "authentication": "token",
                "authentication_token": "t",
            },
            False,
        ),
    ],
    ids=["default", "port-only", "all-ipv4", "private-ip", "loopback", "token"],
)
def test_cedar_reachable_beyond_loopback_without_a_token_logs_a_warning(
    options: dict[str, str], *, warns: bool
) -> None:
    with capture_logs() as logs:
        CedarRunner(options=CedarServerOptions(**options))

    warnings = [line for line in logs.text if EXPOSURE_WARNING in line]
    assert len(warnings) == (1 if warns else 0)
    if warns:
        assert "OPAL_INLINE_CEDAR_CONFIG" in warnings[0]
