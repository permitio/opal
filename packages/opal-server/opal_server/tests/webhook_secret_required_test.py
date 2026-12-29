"""A server with a git policy repository refuses to start without a strong webhook secret.

The secret must be at least 16 characters long. With a git policy source
and ``OPAL_POLICY_REPO_URL`` set, ``POST /webhook`` starts a policy check
for a git webhook that passes its check against
``OPAL_POLICY_REPO_WEBHOOK_SECRET``, also on a server that only polls the
repository. With ``OPAL_POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET`` on, the
default, a server whose secret is missing or shorter than 16 characters does
not start: it logs an ERROR naming both settings, never the secret or its
length. Two cases start with a WARNING instead
(webhook_secret_startup_warning_test.py): ``OPAL_AUTH_DISABLED=true``, when
every route is open anyway, and the setting turned off. Without
``OPAL_POLICY_REPO_URL`` (a data-only server, or a scopes server with no
default scope) the route starts no check, and nothing is checked. With an
API policy source the webhook takes a datasource token, and nothing is
checked either.

``opal-server run`` refuses before it starts an engine: with several
workers, uvicorn starts a worker again each time one stops at start, so the
server's own refusal would not end the command. The scope preload refuses
before it clones (preload_refusals_test.py).
"""

from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from opal_common.config import opal_common_config
from opal_common.tests.keyless_start import free_port, keyless_env, run
from opal_common.tests.log_capture import capture_records
from opal_server import cli
from opal_server.config import OpalServerConfig, PolicySourceTypes, opal_server_config
from opal_server.policy.webhook.api import get_webhook_router
from opal_server.policy.webhook.deps import (
    extracted_git_changes,
    validate_git_secret_or_throw_factory,
)
from opal_server.server import OpalServer
from opal_server.tests.scoped_topic_subscriptions_test import PRIVATE_KEY
from typer.testing import CliRunner

_REFUSAL = "Cannot start: OPAL_POLICY_REPO_WEBHOOK_SECRET is"
_CLI = ["-c", "from opal_server.cli import cli; cli()"]
#: The policy repository of the servers these tests build.
REPO_URL = "https://git.example.com/policies.git"


def key_files(directory: Path) -> dict[str, str]:
    """Write PRIVATE_KEY's pair to files and return the server's settings for them.

    The server's settings for PRIVATE_KEY's pair, written to files in
    ``directory`` in the settings' default formats (PEM, OpenSSH).
    """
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


pytestmark = pytest.mark.usefixtures("keep_log_sinks")


def _default_requirement(monkeypatch: pytest.MonkeyPatch) -> bool:
    monkeypatch.delenv("OPAL_POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET", raising=False)
    required = OpalServerConfig(prefix="OPAL_").POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET
    assert isinstance(required, bool)
    return required


def start(
    monkeypatch: pytest.MonkeyPatch,
    secret: str | None,
    *,
    auth_disabled: bool = False,
    required: bool | None = None,
    source: PolicySourceTypes = PolicySourceTypes.Git,
    repo_url: str | None = REPO_URL,
) -> OpalServer:
    """Build a server from its settings.

    The settings are the keys, or no key and ``OPAL_AUTH_DISABLED``;
    ``required`` None for the setting's default; ``repo_url`` its
    ``OPAL_POLICY_REPO_URL``.
    """
    with_keys = not auth_disabled
    monkeypatch.setattr(opal_server_config, "AUTH_PRIVATE_KEY", PRIVATE_KEY if with_keys else None)
    monkeypatch.setattr(
        opal_common_config,
        "AUTH_PUBLIC_KEY",
        PRIVATE_KEY.public_key() if with_keys else None,
    )
    monkeypatch.setattr(opal_common_config, "AUTH_DISABLED", auth_disabled)
    if required is None:
        required = _default_requirement(monkeypatch)
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET", required)
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_WEBHOOK_SECRET", secret)
    monkeypatch.setattr(opal_server_config, "POLICY_SOURCE_TYPE", source)
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", repo_url)
    return OpalServer(
        init_policy_watcher=False,
        init_publisher=False,
        broadcaster_uri=None,
        enable_jwks_endpoint=False,
        master_token="master",
    )


@pytest.mark.parametrize("secret", [None, "", "Q" * 15], ids=["unset", "empty", "15 characters"])
def test_by_default_a_server_with_keys_refuses_a_missing_or_short_secret(
    monkeypatch: pytest.MonkeyPatch, secret: str | None
) -> None:
    with capture_records() as logs, pytest.raises(ValueError, match=_REFUSAL) as refusal:
        start(monkeypatch, secret)

    message = str(refusal.value)
    assert message.startswith(_REFUSAL)
    assert "only polls" in message
    assert "OPAL_POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET=false" in message
    if secret is not None and secret != "":
        assert secret not in message
        assert "15" not in message
    [logged] = [r for r in logs.deployed if r["level"].name == "ERROR"]
    assert logged["message"] == message


@pytest.mark.parametrize("secret", ["Q" * 16, "y" * 64])
def test_by_default_a_secret_of_16_characters_or_more_starts(
    monkeypatch: pytest.MonkeyPatch, secret: str
) -> None:
    with capture_records() as logs:
        start(monkeypatch, secret)

    assert [r for r in logs.emitted if "/webhook" in r["message"]] == []


def test_an_api_policy_source_is_not_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    with capture_records() as logs:
        start(monkeypatch, None, source=PolicySourceTypes.Api)

    assert [r for r in logs.emitted if "/webhook" in r["message"]] == []


@pytest.mark.parametrize("repo_url", [None, ""], ids=["no URL", "empty URL"])
@pytest.mark.parametrize("secret", [None, "Q" * 5], ids=["no secret", "5 characters"])
def test_without_a_repository_url_the_secret_is_not_checked(
    monkeypatch: pytest.MonkeyPatch, repo_url: str | None, secret: str | None
) -> None:
    """Without a repository URL the server starts with neither a refusal nor a warning.

    Keys and a git source, but no ``OPAL_POLICY_REPO_URL``: POST /webhook
    starts no policy check (see the next test), so the server starts with
    neither a refusal nor a warning.

    Mutation: checking the secret whatever the URL refuses to start.
    """
    with capture_records() as logs:
        start(monkeypatch, secret, repo_url=repo_url)

    assert [r for r in logs.emitted if r["level"].name == "ERROR"] == []
    assert [r for r in logs.emitted if "/webhook" in r["message"]] == []


@pytest.mark.parametrize(
    ("repo_url", "starts_check"),
    [(None, False), ("", False), (REPO_URL, True)],
    ids=["no URL", "empty URL", "URL"],
)
@pytest.mark.parametrize("match_sender_url", [True, False], ids=["sender matched", "any sender"])
def test_post_webhook_starts_a_check_only_with_a_repository_url(
    monkeypatch: pytest.MonkeyPatch,
    repo_url: str | None,
    *,
    starts_check: bool,
    match_sender_url: bool,
) -> None:
    """An unsigned push to POST /webhook starts a check only with a repository URL.

    What the secret check relies on: without a secret, an unsigned push
    to POST /webhook publishes the webhook topic only when
    ``OPAL_POLICY_REPO_URL`` is set.
    """
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", repo_url)
    published: list[str] = []

    async def publish(topic: str) -> None:
        published.append(topic)

    app = FastAPI()
    app.include_router(
        get_webhook_router(
            [Depends(validate_git_secret_or_throw_factory(None))],
            Depends(extracted_git_changes),
            PolicySourceTypes.Git,
            publish,
            webhook_config=opal_server_config.POLICY_REPO_WEBHOOK_PARAMS.model_copy(
                update={"match_sender_url": match_sender_url}
            ),
        )
    )

    response = TestClient(app).post(
        "/webhook",
        json={"ref": "refs/heads/master", "repository": {"clone_url": REPO_URL}},
        headers={"X-GitHub-Event": "push"},
    )

    assert response.status_code == 200
    expected = [opal_server_config.POLICY_REPO_WEBHOOK_TOPIC] if starts_check else []
    assert published == expected


@pytest.fixture
def engine_starts(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The options of each run_uvicorn, which is replaced: it would start the server."""
    started: list[dict[str, Any]] = []
    monkeypatch.setenv("UVICORN_NUM_WORKERS", "1")  # run sets it: put back after the test
    monkeypatch.setattr(
        cli, "run_uvicorn", lambda _app_path, _workers, **options: started.append(options)
    )
    return started


@pytest.mark.parametrize(
    ("auth_disabled", "required", "repo_url", "starts"),
    [
        (False, True, REPO_URL, False),
        (False, False, REPO_URL, True),
        (True, True, REPO_URL, True),
        (False, True, None, True),
    ],
    ids=["keys", "strong secret not required", "auth off", "no repository URL"],
)
def test_opal_server_run_checks_the_secret_before_the_engine(
    monkeypatch: pytest.MonkeyPatch,
    engine_starts: list[dict[str, Any]],
    *,
    auth_disabled: bool,
    required: bool,
    repo_url: str | None,
    starts: bool,
) -> None:
    """``opal-server run`` refuses a short secret before an engine starts.

    A short secret with keys and a repository URL refuses with exit code 1
    and the refusal on stderr, and no engine starts; with either opt-out, or
    without a repository URL, the engine starts as before.

    Mutation: without the check in ``run``, the engine starts.
    """
    monkeypatch.setattr(
        opal_common_config,
        "AUTH_PUBLIC_KEY",
        None if auth_disabled else PRIVATE_KEY.public_key(),
    )
    monkeypatch.setattr(
        opal_server_config, "AUTH_PRIVATE_KEY", None if auth_disabled else PRIVATE_KEY
    )
    monkeypatch.setattr(opal_common_config, "AUTH_DISABLED", auth_disabled)
    monkeypatch.setattr(opal_server_config, "POLICY_SOURCE_TYPE", PolicySourceTypes.Git)
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_WEBHOOK_SECRET", "Q" * 5)
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET", required)
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", repo_url)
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


def test_opal_server_run_with_a_short_secret_and_two_workers_exits(tmp_path: Path) -> None:
    """``opal-server run`` with a short secret and two workers exits instead of starting them.

    A new interpreter, as a deployment runs it: keys, the default git
    policy source, a repository, a 5-character secret, and 2 uvicorn
    workers, which would start each other again without end.
    """
    env = keyless_env(
        **key_files(tmp_path),
        OPAL_POLICY_REPO_URL=REPO_URL,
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
