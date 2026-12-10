"""A server with a git policy source refuses to start without a webhook secret
of at least 16 characters.

With a git policy source, ``POST /webhook`` checks git webhooks against
``OPAL_POLICY_REPO_WEBHOOK_SECRET``, also on a server that only polls the
repository. With ``OPAL_POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET`` on, the
default, a server whose secret is missing or shorter than 16 characters does
not start: it logs an ERROR naming both settings, never the secret or its
length. Two cases start with a WARNING instead
(webhook_secret_startup_warning_test.py): ``OPAL_AUTH_DISABLED=true``, when
every route is open anyway, and the setting turned off. With an API policy
source the webhook takes a datasource token, and nothing is checked.

``opal-server run`` refuses before it starts an engine: with several
workers, uvicorn starts a worker again each time one stops at start, so the
server's own refusal would not end the command. The scope preload refuses
before it clones (preload_refusals_test.py).
"""

from pathlib import Path
from typing import Dict, List, Optional

import pytest
import uvicorn
from cryptography.hazmat.primitives import serialization
from opal_common.config import opal_common_config
from opal_common.tests.keyless_start import free_port, keyless_env, run
from opal_common.tests.log_capture import capture_records
from opal_server import cli
from opal_server.config import OpalServerConfig, PolicySourceTypes, opal_server_config
from opal_server.server import OpalServer
from opal_server.tests.scoped_topic_subscriptions_test import PRIVATE_KEY
from typer.testing import CliRunner

_REFUSAL = "Cannot start: OPAL_POLICY_REPO_WEBHOOK_SECRET is"
_CLI = ["-c", "from opal_server.cli import cli; cli()"]


def key_files(directory: Path) -> Dict[str, str]:
    """The server's settings for PRIVATE_KEY's pair, written to files in
    ``directory`` in the settings' default formats (PEM, OpenSSH)."""
    private = directory / "opal-auth-key.pem"
    public = directory / "opal-auth-key.pub"
    private.write_bytes(
        PRIVATE_KEY.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    public.write_bytes(
        PRIVATE_KEY.public_key().public_bytes(
            serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
        )
    )
    return {"OPAL_AUTH_PRIVATE_KEY": str(private), "OPAL_AUTH_PUBLIC_KEY": str(public)}


@pytest.fixture(autouse=True)
def keep_log_sinks(monkeypatch):
    monkeypatch.setattr("opal_server.server.configure_logs", lambda: None)


def _default_requirement(monkeypatch) -> bool:
    monkeypatch.delenv("OPAL_POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET", raising=False)
    return OpalServerConfig(prefix="OPAL_").POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET


def start(
    monkeypatch,
    secret: Optional[str],
    *,
    auth_disabled: bool = False,
    required: Optional[bool] = None,
    source: PolicySourceTypes = PolicySourceTypes.Git,
) -> OpalServer:
    """A server built from its settings: the keys, or no key and
    ``OPAL_AUTH_DISABLED``; ``required`` None for the setting's default."""
    with_keys = not auth_disabled
    monkeypatch.setattr(
        opal_server_config, "AUTH_PRIVATE_KEY", PRIVATE_KEY if with_keys else None
    )
    monkeypatch.setattr(
        opal_common_config,
        "AUTH_PUBLIC_KEY",
        PRIVATE_KEY.public_key() if with_keys else None,
    )
    monkeypatch.setattr(opal_common_config, "AUTH_DISABLED", auth_disabled)
    if required is None:
        required = _default_requirement(monkeypatch)
    monkeypatch.setattr(
        opal_server_config, "POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET", required
    )
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_WEBHOOK_SECRET", secret)
    monkeypatch.setattr(opal_server_config, "POLICY_SOURCE_TYPE", source)
    return OpalServer(
        init_policy_watcher=False,
        init_publisher=False,
        broadcaster_uri=None,
        enable_jwks_endpoint=False,
        master_token="master",
    )


@pytest.mark.parametrize(
    "secret", [None, "", "Q" * 15], ids=["unset", "empty", "15 characters"]
)
def test_by_default_a_server_with_keys_refuses_a_missing_or_short_secret(
    monkeypatch, secret
):
    with capture_records() as logs, pytest.raises(ValueError) as refusal:
        start(monkeypatch, secret)

    message = str(refusal.value)
    assert message.startswith(_REFUSAL)
    assert "only polls" in message
    assert "OPAL_POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET=false" in message
    if secret:
        assert secret not in message
        assert "15" not in message
    [logged] = [r for r in logs.deployed if r["level"].name == "ERROR"]
    assert logged["message"] == message


@pytest.mark.parametrize("secret", ["Q" * 16, "y" * 64])
def test_by_default_a_secret_of_16_characters_or_more_starts(monkeypatch, secret):
    with capture_records() as logs:
        start(monkeypatch, secret)

    assert [r for r in logs.emitted if "/webhook" in r["message"]] == []


@pytest.mark.parametrize("auth_disabled", [False, True], ids=["keys", "auth off"])
def test_an_api_policy_source_is_not_checked(monkeypatch, auth_disabled):
    with capture_records() as logs:
        start(
            monkeypatch,
            None,
            auth_disabled=auth_disabled,
            source=PolicySourceTypes.Api,
        )

    assert [r for r in logs.emitted if "/webhook" in r["message"]] == []


def test_the_setting_is_on_by_default(monkeypatch):
    assert _default_requirement(monkeypatch) is True


@pytest.fixture
def engine_starts(monkeypatch) -> List[dict]:
    """The options of each uvicorn.run, which is replaced: it would start the
    server."""
    started: List[dict] = []
    monkeypatch.setattr(
        uvicorn, "run", lambda app_path, **options: started.append(options)
    )
    return started


@pytest.mark.parametrize(
    "auth_disabled, required, starts",
    [(False, True, False), (False, False, True), (True, True, True)],
    ids=["keys", "strong secret not required", "auth off"],
)
def test_opal_server_run_checks_the_secret_before_the_engine(
    monkeypatch, engine_starts, auth_disabled, required, starts
):
    """A short secret with keys refuses with exit code 1 and the refusal on
    stderr, and no engine starts; with either opt-out the engine starts as
    before.

    Mutation: without the check in ``run``, the engine starts.
    """
    monkeypatch.setattr(
        opal_common_config,
        "AUTH_PUBLIC_KEY",
        None if auth_disabled else PRIVATE_KEY.public_key(),
    )
    monkeypatch.setattr(opal_common_config, "AUTH_DISABLED", auth_disabled)
    monkeypatch.setattr(opal_server_config, "POLICY_SOURCE_TYPE", PolicySourceTypes.Git)
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_WEBHOOK_SECRET", "Q" * 5)
    monkeypatch.setattr(
        opal_server_config, "POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET", required
    )
    monkeypatch.setattr(opal_server_config, "SERVER_WORKER_COUNT", 2)

    result = CliRunner().invoke(cli.app, ["run"])

    if starts:
        assert result.exit_code == 0, result.output
        assert len(engine_starts) == 1
        assert _REFUSAL not in result.stderr
    else:
        assert result.exit_code == 1, result.output
        assert engine_starts == []
        assert result.stderr.startswith(_REFUSAL)
        assert "Starting OPAL Server" not in result.stdout


def test_opal_server_run_with_a_short_secret_and_two_workers_exits(tmp_path):
    """A new interpreter, as a deployment runs it: keys, the default git
    policy source, a 5-character secret, and 2 uvicorn workers, which would
    start each other again without end."""
    env = keyless_env(
        **key_files(tmp_path),
        OPAL_POLICY_REPO_WEBHOOK_SECRET="Q" * 5,
        OPAL_SERVER_WORKER_COUNT="2",
        OPAL_SERVER_HOST="127.0.0.1",
        OPAL_SERVER_BIND_PORT=str(free_port()),
    )
    for name in (
        "OPAL_POLICY_SOURCE_TYPE",
        "OPAL_POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET",
    ):
        env.pop(name, None)

    result = run([*_CLI, "run"], env, tmp_path)

    assert result.returncode == 1, result.stderr
    assert _REFUSAL in result.stderr
    assert "OPAL_POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET=false" in result.stderr
    assert "Traceback" not in result.stderr
    assert "Starting OPAL Server" not in result.stdout
