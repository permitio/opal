"""opal-server refuses to start without a public key, unless authentication
is turned off on purpose.

Without ``OPAL_AUTH_PUBLIC_KEY`` every route and ``/ws`` would take requests
without a token. The server stops at startup instead, with an error naming
both ways out: set the keys, or set ``OPAL_AUTH_DISABLED=true`` for local
use. ``OPAL_AUTH_DISABLED=true`` with a public key set is a contradiction,
and stops it too. With the opt-out and no key it starts as before, with its
WARNING that authentication is off. A server given a signer of its own is
not checked.

Only running the server refuses: ``opal-server run`` stops before it starts
an engine, and a server that gunicorn or uvicorn starts stops with the error
in its log, with the default ``OPAL_LOG_MODULE_EXCLUDE_LIST``. With scopes
on, gunicorn's master refuses before the scope preload clones anything
(preload_refusals_test.py). The other commands work without keys.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Iterator

import pytest
from opal_common.config import opal_common_config
from opal_common.tests.keyless_start import (
    REPO_ROOT,
    error_lines,
    free_port,
    keyless_env,
    run,
)
from opal_common.tests.log_capture import capture_records
from opal_server.config import opal_server_config
from opal_server.server import OpalServer
from opal_server.tests.scoped_topic_subscriptions_test import PRIVATE_KEY
from opal_server.tests.token_route_master_token_test import _signer

_NO_KEY = "Cannot start: OPAL_AUTH_PUBLIC_KEY is not set"
_CONTRADICTION = "Cannot start: OPAL_AUTH_DISABLED=true turns authentication off"
_CLI = ["-c", "from opal_server.cli import cli; cli()"]


@pytest.fixture(autouse=True)
def keep_log_sinks(monkeypatch):
    monkeypatch.setattr("opal_server.server.configure_logs", lambda: None)


def _settings(monkeypatch, with_keys: bool, auth_disabled: bool) -> None:
    monkeypatch.setattr(
        opal_server_config, "AUTH_PRIVATE_KEY", PRIVATE_KEY if with_keys else None
    )
    monkeypatch.setattr(
        opal_common_config,
        "AUTH_PUBLIC_KEY",
        PRIVATE_KEY.public_key() if with_keys else None,
    )
    monkeypatch.setattr(opal_common_config, "AUTH_DISABLED", auth_disabled)
    # With authentication on, a git policy source starts only with a strong webhook secret.
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_WEBHOOK_SECRET", "w" * 16)


def _server(**kwargs) -> OpalServer:
    return OpalServer(
        init_policy_watcher=False,
        init_publisher=False,
        broadcaster_uri=None,
        enable_jwks_endpoint=False,
        master_token="master",
        **kwargs,
    )


def test_without_a_public_key_the_server_refuses_to_start(monkeypatch):
    _settings(monkeypatch, with_keys=False, auth_disabled=False)

    with capture_records() as logs, pytest.raises(ValueError) as refusal:
        _server()

    message = str(refusal.value)
    assert message.startswith(_NO_KEY)
    assert "OPAL_AUTH_PRIVATE_KEY and OPAL_AUTH_PUBLIC_KEY" in message
    assert "OPAL_AUTH_DISABLED=true" in message
    [logged] = [r for r in logs.deployed if r["message"] == message]
    assert logged["level"].name == "ERROR"


def test_auth_disabled_with_a_public_key_refuses_to_start(monkeypatch):
    _settings(monkeypatch, with_keys=True, auth_disabled=True)

    with capture_records() as logs, pytest.raises(ValueError) as refusal:
        _server()

    message = str(refusal.value)
    assert message.startswith(_CONTRADICTION)
    assert "OPAL_AUTH_PUBLIC_KEY is set" in message
    [logged] = [r for r in logs.deployed if r["message"] == message]
    assert logged["level"].name == "ERROR"


def test_auth_disabled_without_a_key_starts_with_authentication_off(monkeypatch):
    _settings(monkeypatch, with_keys=False, auth_disabled=True)

    with capture_records() as logs:
        server = _server()

    assert not server.signer.enabled
    [warning] = [
        r for r in logs.deployed if r["message"].startswith("Authentication is off:")
    ]
    assert warning["level"].name == "WARNING"


def test_with_keys_the_server_starts_with_authentication_on(monkeypatch):
    _settings(monkeypatch, with_keys=True, auth_disabled=False)

    assert _server().signer.enabled


def test_a_signer_passed_in_is_not_checked(monkeypatch):
    _settings(monkeypatch, with_keys=False, auth_disabled=False)

    assert not _server(signer=_signer(with_keys=False)).signer.enabled


def test_opal_server_run_without_keys_exits_with_the_error_on_stderr(tmp_path):
    # Several workers: uvicorn starts a worker again when it stops at startup,
    # so only a refusal before the engine starts ends the command.
    env = keyless_env(
        OPAL_SERVER_WORKER_COUNT="2",
        OPAL_SERVER_HOST="127.0.0.1",
        OPAL_SERVER_BIND_PORT=str(free_port()),
    )

    result = run([*_CLI, "run"], env, tmp_path)

    assert result.returncode == 1, result.stderr
    assert _NO_KEY in result.stderr
    assert "OPAL_AUTH_DISABLED=true" in result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize(
    "engine",
    [
        [
            "-m",
            "gunicorn",
            "-k",
            "uvicorn_worker.UvicornWorker",
            "-c",
            str(REPO_ROOT / "scripts" / "gunicorn_conf.py"),
            "--workers",
            "1",
            "opal_server.main:app",
        ],
        ["-m", "uvicorn", "opal_server.main:app"],
    ],
    ids=["gunicorn", "uvicorn"],
)
def test_under_an_engine_the_error_is_in_the_log_on_stderr(engine, tmp_path):
    port = str(free_port())
    bind = ["-b", f"127.0.0.1:{port}"] if "gunicorn" in engine else ["--port", port]

    result = run([*engine, *bind], keyless_env(), tmp_path)

    assert result.returncode != 0, result.stderr
    assert [line for line in error_lines(result.stderr) if _NO_KEY in line]


class _TokenRoute(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        self.rfile.read(int(self.headers["Content-Length"]))
        body = json.dumps({"token": "issued-token"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args) -> None:
        pass


@pytest.fixture
def token_route() -> Iterator[str]:
    """The URL of a stand-in for a server's ``POST /token``."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _TokenRoute)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    "command",
    [["print-config"], ["generate-secret"], ["run", "--help"]],
    ids=lambda command: " ".join(command),
)
def test_other_commands_work_without_keys(command, tmp_path):
    result = run([*_CLI, *command], keyless_env(), tmp_path)

    assert result.returncode == 0, result.stderr
    assert "Cannot start" not in result.stderr


def test_obtain_token_works_without_keys(token_route, tmp_path):
    command = ["obtain-token", "--master-token", "master", "--server-url", token_route]

    result = run([*_CLI, *command], keyless_env(), tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith("issued-token")
