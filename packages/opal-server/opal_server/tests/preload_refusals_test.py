"""A scopes server that may not start refuses before the scope preload reads or clones a scope.

A scopes server that may not start for its keys or its webhook secret
refuses before the scope preload reads or clones a scope.

The images run gunicorn, whose master runs ``preload_scopes()``
(``scripts/gunicorn_conf.py``, ``when_ready``) before any worker exists.
The preload refuses as a worker would, before it reads a scope, clones one
or configures the metrics: without ``OPAL_AUTH_PUBLIC_KEY`` and without
``OPAL_AUTH_DISABLED=true`` (auth_required_at_start_test.py), with a public
key that cannot verify tokens signed with ``OPAL_AUTH_JWT_ALGORITHM`` or further
keys in ``OPAL_AUTH_VERIFICATION_KEYS`` it cannot use, with two keys that are not
one pair, with an ``OPAL_AUTH_REVOKED_TOKEN_IDS`` it cannot read, and, with
authentication on, a git policy source and ``OPAL_POLICY_REPO_URL`` (the
default scope, which ``POST /webhook`` refreshes with every other scope), with
a webhook secret missing or shorter than 16 characters
(webhook_secret_required_test.py). Each refusal has a worker's text and is
logged at ERROR, once: gunicorn's master then ends with exit code 3 and no
Traceback. With either opt-out, or without ``OPAL_POLICY_REPO_URL``, the
preload goes on as before.

``opal-server run`` refuses before it starts an engine on the scope settings
a worker refuses (its git settings, ``OPAL_SCOPES_GIT_ALLOWED_HOSTS``,
``OPAL_SCOPES_READY_REQUIRED_REPOS``, the missing-scope settings,
``OPAL_SCOPES_KEEP_LAST_POLICY`` and the scope record keys), as the preload does. It
prints the check's message on stderr and exits 1. What the
checks log goes out with OPAL's log settings, each line once per process:
with one uvicorn worker, the worker checks again in the command's process.
Without ``OPAL_SCOPES`` it runs none of them. The app started with
``uvicorn --workers 2`` directly stops too: each worker logs the refusal and
exits with status 3, on which uvicorn's supervisor stops.

The scope store and the git ops are recorded; the ops still run, on a
local origin.
"""

import json
import os
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Never

import opal_server.scopes.task as task_module
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import APIRouter
from opal_common import logger as opal_common_logger
from opal_common.authentication.startup_check import SERVER_KEY_SETTINGS
from opal_common.authentication.types import JWTAlgorithm
from opal_common.config import opal_common_config
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_common.tests.keyless_start import (
    REPO_ROOT,
    error_lines,
    free_port,
    keyless_env,
    run,
)
from opal_common.tests.log_capture import CapturedRecords, capture_records
from opal_server import cli, git_cli, git_fetcher, startup_checks
from opal_server import server as server_module
from opal_server.config import PolicySourceTypes, opal_server_config
from opal_server.git_cli import validate_git_cli_settings
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes.last_policy import validate_keep_last_policy_settings
from opal_server.scopes.missing_scope import validate_missing_scope_settings
from opal_server.scopes.policy_copies import PolicyCopies
from opal_server.scopes.readiness import validate_required_repos
from opal_server.scopes.record_encryption import validate_record_key_settings
from opal_server.scopes.source_url import validate_source_url_settings
from opal_server.server import OpalServer
from opal_server.tests.conftest import GitOrigin
from opal_server.tests.policy_copies_fakes import sealing_key
from opal_server.tests.scoped_topic_subscriptions_test import PRIVATE_KEY
from opal_server.tests.webhook_secret_required_test import REPO_URL, key_files
from typer.testing import CliRunner

_CLI = ["-c", "from opal_server.cli import cli; cli()"]
_UVICORN = ["-m", "uvicorn", "opal_server.main:app", "--workers", "2"]
_NO_KEY = "Cannot start: OPAL_AUTH_PUBLIC_KEY is not set"
_WEAK_SECRET = "Cannot start: OPAL_POLICY_REPO_WEBHOOK_SECRET is"
_NOT_ONE_PAIR = "Cannot start: OPAL_AUTH_PRIVATE_KEY and OPAL_AUTH_PUBLIC_KEY are not one key pair"
#: The private key of another pair than PRIVATE_KEY's.
_FURTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_CANNOT_VERIFY = "The public key (OPAL_AUTH_PUBLIC_KEY) cannot verify tokens signed"
_SYMMETRIC_KEY = "OPAL_AUTH_VERIFICATION_KEYS: key 's' is a symmetric key"
_SYMMETRIC_KEYS = json.dumps(
    {"keys": [{"kty": "oct", "k": "MDAwMDAwMDA", "kid": "s", "alg": "HS256"}]}
)
_PRELOADING = "Preloading repo clones for scopes"
_STRONG_SECRET = "w" * 16
_SHORT_SECRET = "w" * 5
#: A missing-scope setting a scopes server refuses, and the refusal.
_REFUSED_WEBHOOK_URL = "ftp://hooks.example.test/x"
_WEBHOOK_URL_REFUSAL = (
    "OPAL_SCOPES_MISSING_SCOPE_WEBHOOK_URL (ftp://hooks.example.test) is not an "
    "http:// or https:// URL with a host"
)
#: How the settings load ends on a missing-scope mode it cannot read.
_UNREADABLE_MODE = (
    "Configuration error: OPAL_SCOPES_MISSING_SCOPE='bogus' is not one of default, not_found"
)


@dataclass
class _Recorded:
    """What a preload used: scope stores, scope reads, clones, fetches and metrics configurations.

    What a preload used: the scope stores it made, the scope reads, the
    clones and fetches it ran (by URL), and the metrics configurations.
    """

    stores: int = 0
    reads: list[str] = field(default_factory=list)
    clones: list[str] = field(default_factory=list)
    fetches: list[str] = field(default_factory=list)
    metrics_configured: int = 0


@pytest.fixture
def recorded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, git_origin: GitOrigin, no_redis: None
) -> Iterator[_Recorded]:
    """A preload in scopes mode over one scope on ``git_origin``, with what it uses recorded.

    A preload in scopes mode over one scope on ``git_origin``, with
    logging already configured (as ``when_ready`` leaves it), and what it
    uses recorded.
    """
    del no_redis  # requested for its setup only
    seen = _Recorded()
    scope = Scope(
        scope_id="s1",
        policy=GitPolicyScopeSource(
            source_type="git", url=git_origin.url, branch="master", auth=NoAuthData()
        ),
    )

    class _Store:
        def __init__(self, _db: object) -> None:
            seen.stores += 1

        async def all(self) -> list[Scope]:
            seen.reads.append("all")
            return [scope]

        async def get(self, scope_id: str) -> Scope:
            seen.reads.append(scope_id)
            return scope

    def configure_server_metrics() -> None:
        seen.metrics_configured += 1

    real_cli_clone = git_fetcher.cli_clone
    real_cli_fetch = git_fetcher.cli_fetch

    async def cli_clone(url: str, *args: Any, **kwargs: Any) -> None:
        seen.clones.append(url)
        return await real_cli_clone(url, *args, **kwargs)

    async def cli_fetch(
        repo_path: Path, remote: str, source: GitPolicyScopeSource, **kwargs: Any
    ) -> None:
        seen.fetches.append(source.url)
        return await real_cli_fetch(repo_path, remote, source, **kwargs)

    monkeypatch.setattr(opal_common_logger, "_logs_configured", True)
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path / "base"))
    monkeypatch.setattr(task_module, "ScopeRepository", _Store)
    monkeypatch.setattr(task_module, "configure_server_metrics", configure_server_metrics)
    monkeypatch.setattr(git_fetcher, "cli_clone", cli_clone)
    monkeypatch.setattr(git_fetcher, "cli_fetch", cli_fetch)
    yield seen
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()


def _settings(
    monkeypatch: pytest.MonkeyPatch,
    *,
    keys: bool,
    auth_disabled: bool,
    secret: str | None,
    required: bool = True,
    repo_url: str | None = REPO_URL,
    algorithm: JWTAlgorithm = JWTAlgorithm.RS256,
    verification_keys: str | None = None,
    private_key: rsa.RSAPrivateKey = PRIVATE_KEY,
    revoked_token_ids: str = "",
) -> None:
    """The server's keys and further keys, OPAL_AUTH_DISABLED, and a git source with this secret.

    The server's keys (or none) for tokens signed with ``algorithm``, these
    further keys (``OPAL_AUTH_VERIFICATION_KEYS``), ``OPAL_AUTH_DISABLED``, and
    a git policy source with this webhook secret, which ``required`` says must
    be strong, and this ``OPAL_POLICY_REPO_URL``.
    """
    monkeypatch.setattr(opal_server_config, "AUTH_PRIVATE_KEY", private_key if keys else None)
    monkeypatch.setattr(opal_server_config, "AUTH_REVOKED_TOKEN_IDS", revoked_token_ids)
    monkeypatch.setattr(
        opal_common_config,
        "AUTH_PUBLIC_KEY",
        PRIVATE_KEY.public_key() if keys else None,
    )
    monkeypatch.setattr(opal_common_config, "AUTH_JWT_ALGORITHM", algorithm)
    monkeypatch.setattr(opal_common_config, "AUTH_SIGNING_KID", None)
    monkeypatch.setattr(opal_common_config, "AUTH_VERIFICATION_KEYS", verification_keys)
    monkeypatch.setattr(opal_common_config, "AUTH_DISABLED", auth_disabled)
    monkeypatch.setattr(opal_server_config, "POLICY_SOURCE_TYPE", PolicySourceTypes.Git)
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", repo_url)
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_WEBHOOK_SECRET", secret)
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET", required)


@pytest.mark.parametrize(
    ("settings", "refusal"),
    [
        ({"keys": False, "auth_disabled": False, "secret": _STRONG_SECRET}, _NO_KEY),
        ({"keys": True, "auth_disabled": False, "secret": _SHORT_SECRET}, _WEAK_SECRET),
        ({"keys": True, "auth_disabled": False, "secret": None}, _WEAK_SECRET),
        (
            {
                "keys": True,
                "auth_disabled": False,
                "secret": _STRONG_SECRET,
                "algorithm": JWTAlgorithm.ES256,
            },
            _CANNOT_VERIFY,
        ),
        (
            {
                "keys": True,
                "auth_disabled": False,
                "secret": _STRONG_SECRET,
                "verification_keys": _SYMMETRIC_KEYS,
            },
            _SYMMETRIC_KEY,
        ),
        (
            {
                "keys": True,
                "auth_disabled": False,
                "secret": _STRONG_SECRET,
                "private_key": _FURTHER_KEY,
            },
            _NOT_ONE_PAIR,
        ),
        (
            {
                "keys": True,
                "auth_disabled": False,
                "secret": _STRONG_SECRET,
                "revoked_token_ids": "[1",
            },
            "Cannot start: OPAL_AUTH_REVOKED_TOKEN_IDS starts with '['",
        ),
    ],
    ids=[
        "no keys",
        "5-character secret",
        "no secret",
        "RSA key, ES256",
        "symmetric further key",
        "key pair mismatch",
        "revoked token ids",
    ],
)
def test_the_preload_refuses_before_it_reads_or_clones_a_scope(
    recorded: _Recorded, monkeypatch: pytest.MonkeyPatch, settings: dict[str, Any], refusal: str
) -> None:
    """The preload refuses before it reads or clones a scope.

    Mutation: the refusals after the sync, or not in the preload at all,
    let the preload read and clone the scope first.
    """
    _settings(monkeypatch, **settings)

    with (
        capture_records() as logs,
        pytest.raises(ValueError, match=re.escape(refusal)) as refused,
    ):
        task_module.ScopesPolicyWatcherTask.preload_scopes()

    message = str(refused.value)
    assert message.startswith(refusal)
    if refusal == _NO_KEY:
        assert SERVER_KEY_SETTINGS in message
    [logged] = [r for r in logs.deployed if r["level"].name == "ERROR"]
    assert logged["message"] == message
    assert [r for r in logs.emitted if r["message"] == _PRELOADING] == []
    assert recorded == _Recorded(), "the preload used the scopes before it refused"


@pytest.mark.parametrize(
    "settings",
    [
        {
            "keys": True,
            "auth_disabled": False,
            "secret": _SHORT_SECRET,
            "required": False,
        },
        {"keys": False, "auth_disabled": True, "secret": _SHORT_SECRET},
        {"keys": False, "auth_disabled": True, "secret": None},
        {"keys": True, "auth_disabled": False, "secret": _STRONG_SECRET},
        {"keys": True, "auth_disabled": False, "secret": None, "repo_url": None},
    ],
    ids=[
        "strong secret not required",
        "auth off, short secret",
        "auth off, no secret",
        "keys and a strong secret",
        "keys, no secret, no default scope",
    ],
)
def test_the_preload_clones_the_scopes_when_nothing_is_refused(
    recorded: _Recorded,
    monkeypatch: pytest.MonkeyPatch,
    git_origin: GitOrigin,
    settings: dict[str, Any],
) -> None:
    _settings(monkeypatch, **settings)

    with capture_records() as logs:
        task_module.ScopesPolicyWatcherTask.preload_scopes()

    assert [r for r in logs.emitted if r["level"].name == "ERROR"] == []
    assert recorded.clones == [git_origin.url]
    assert recorded.metrics_configured == 1


#: What OPAL_SCOPES_KEEP_LAST_POLICY=redis needs, as a server that starts has it.
_COPIES_IN_REDIS = {
    "SCOPES_KEEP_LAST_POLICY": "redis",
    "SCOPES_SECRETS_KEY": sealing_key("k1"),
    "SCOPES_GIT_CLONE_PER_CREDENTIALS": True,
    "SCOPES_GIT_FETCH_PRUNE": False,
    "SCOPES_REMOTE_CHECK_INTERVAL": 600.0,
}


def _make_a_worker() -> None:
    OpalServer(init_policy_watcher=False, broadcaster_uri=None, enable_jwks_endpoint=False)


@pytest.mark.parametrize(
    "start",
    [task_module.ScopesPolicyWatcherTask.preload_scopes, _make_a_worker],
    ids=["preload", "worker"],
)
@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("SCOPES_SECRETS_KEY", None),
        ("SCOPES_SECRETS_KEY", " "),
        ("SCOPES_GIT_CLONE_PER_CREDENTIALS", False),
        ("SCOPES_GIT_FETCH_PRUNE", True),
        ("SCOPES_REMOTE_CHECK_INTERVAL", 0.0),
        ("SCOPES_REMOTE_CHECK_INTERVAL", float("inf")),
    ],
)
def test_no_server_starts_that_could_not_keep_copies_in_redis(
    recorded: _Recorded,
    monkeypatch: pytest.MonkeyPatch,
    *,
    setting: str,
    value: object,
    start: Callable[[], None],
) -> None:
    """The refusal names the setting to change, and none that is right.

    Mutation: without the check of a setting the server starts, and either makes no copy or
    makes one that a scope with other credentials gets.
    """
    _settings(monkeypatch, keys=True, auth_disabled=False, secret=_STRONG_SECRET)
    for name, fits in _COPIES_IN_REDIS.items():
        monkeypatch.setattr(opal_server_config, name, fits)
    startup_checks.check_scopes_settings()
    monkeypatch.setattr(opal_server_config, setting, value)

    with pytest.raises(ValueError, match="OPAL_SCOPES_KEEP_LAST_POLICY is redis") as refused:
        start()

    named = {name for name in _COPIES_IN_REDIS if f"OPAL_{name}" in str(refused.value)}
    assert named == {"SCOPES_KEEP_LAST_POLICY", setting}
    assert recorded == _Recorded(), "the scopes were used before the refusal"


def test_the_refusal_of_copies_in_redis_names_every_setting_to_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """So that one restart is enough. With ``disk`` and ``off`` none of them matters."""
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "SCOPES_SECRETS_KEY", None)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_PER_CREDENTIALS", False)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_PRUNE", True)
    monkeypatch.setattr(opal_server_config, "SCOPES_REMOTE_CHECK_INTERVAL", 0.0)
    for value in ("off", "disk"):
        monkeypatch.setattr(opal_server_config, "SCOPES_KEEP_LAST_POLICY", value)
        validate_keep_last_policy_settings()
    monkeypatch.setattr(opal_server_config, "SCOPES_KEEP_LAST_POLICY", "redis")

    with pytest.raises(ValueError, match="redis") as refused:
        validate_keep_last_policy_settings()

    assert all(f"OPAL_{name}" in str(refused.value) for name in _COPIES_IN_REDIS)


@pytest.mark.usefixtures("recorded")
@pytest.mark.parametrize(
    ("value", "has_copies"), [("redis", True), ("disk", False), ("off", False)]
)
def test_the_policy_route_of_a_worker_has_the_copies_in_redis_when_on(
    monkeypatch: pytest.MonkeyPatch, value: str, *, has_copies: bool
) -> None:
    """Without them it refuses a scope the policy that another server kept for it."""
    _settings(monkeypatch, keys=True, auth_disabled=False, secret=_STRONG_SECRET)
    monkeypatch.setattr(server_module, "configure_logs", lambda: None)
    for name, fits in _COPIES_IN_REDIS.items():
        monkeypatch.setattr(opal_server_config, name, fits)
    monkeypatch.setattr(opal_server_config, "SCOPES_KEEP_LAST_POLICY", value)
    given: dict[str, Any] = {}
    make = server_module.init_scope_router

    def _router(*args: Any, **kwargs: Any) -> APIRouter:
        given.update(kwargs)
        return make(*args, **kwargs)

    monkeypatch.setattr(server_module, "init_scope_router", _router)
    OpalServer(
        init_policy_watcher=False,
        init_publisher=False,
        broadcaster_uri=None,
        enable_jwks_endpoint=False,
    )

    assert isinstance(given["policy_copies"], PolicyCopies) is has_copies


@pytest.mark.usefixtures("recorded")
def test_the_preload_logs_no_webhook_warning_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    """The preload logs no webhook warning of its own.

    The workers that serve ``POST /webhook`` warn about a weak secret; the
    preload only refuses, so the master's log says no more than before.
    """
    _settings(monkeypatch, keys=True, auth_disabled=False, secret=None, required=False)

    with capture_records() as logs:
        task_module.ScopesPolicyWatcherTask.preload_scopes()

    assert [r for r in logs.emitted if "/webhook" in r["message"]] == []


@pytest.mark.parametrize(
    ("keys", "settings", "refusal"),
    [
        (False, {"OPAL_POLICY_REPO_WEBHOOK_SECRET": _SHORT_SECRET}, _NO_KEY),
        (True, {"OPAL_POLICY_REPO_WEBHOOK_SECRET": _SHORT_SECRET}, _WEAK_SECRET),
        (
            True,
            {
                "OPAL_AUTH_JWT_ALGORITHM": "ES256",
                "OPAL_POLICY_REPO_WEBHOOK_SECRET": _STRONG_SECRET,
            },
            _CANNOT_VERIFY,
        ),
    ],
    ids=["no keys", "short secret", "RSA keys, ES256"],
)
def test_under_gunicorn_the_master_refuses_before_the_preload(
    *, keys: bool, settings: dict[str, str], refusal: str, tmp_path: Path
) -> None:
    """Under gunicorn the master refuses before the preload: exit code 3, no Traceback.

    The images' engine, with scopes on: the master stops with the refusal
    in its log once, no Traceback, and exit code 3, and never starts the
    preload (whose scope store here, a Redis on a closed port, would fail it
    with another error).

    Mutation: without the key check in the preload, the master preloads the
    scopes with RSA keys and ES256; without the exit in
    ``scripts/gunicorn_conf.py``, the refusal ends the master with a
    Traceback and exit code 1.
    """
    port = str(free_port())
    settings = {
        "OPAL_SCOPES": "true",
        "OPAL_BASE_DIR": str(tmp_path / "base"),
        "OPAL_REDIS_URL": f"redis://127.0.0.1:{free_port()}",
        "OPAL_POLICY_REPO_URL": REPO_URL,
        **settings,
    }
    if keys:
        settings.update(key_files(tmp_path))
    env = keyless_env(**settings)
    for name in (
        "OPAL_POLICY_SOURCE_TYPE",
        "OPAL_POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET",
    ):
        env.pop(name, None)
    gunicorn = [
        "-m",
        "gunicorn",
        "-k",
        "uvicorn_worker.UvicornWorker",
        "-c",
        str(REPO_ROOT / "scripts" / "gunicorn_conf.py"),
        "--workers",
        "1",
        "-b",
        f"127.0.0.1:{port}",
        "opal_server.main:app",
    ]

    result = run(gunicorn, env, tmp_path)

    assert result.returncode == 3, result.stderr
    refusals = [line for line in error_lines(result.stderr) if refusal in line]
    assert len(refusals) == 1, result.stderr
    assert "Traceback" not in result.stderr
    assert _PRELOADING not in result.stderr


@pytest.fixture
def engine_starts(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The engine of each start of ``opal-server run``, recorded instead of started.

    The engine of each start of ``opal-server run``: ``run_uvicorn`` and
    ``run_gunicorn`` are replaced, since they would start the server.
    """
    started: list[str] = []
    monkeypatch.setenv("UVICORN_NUM_WORKERS", "1")  # run sets it: put back after the test
    monkeypatch.setattr(cli, "run_uvicorn", lambda *_args, **_kwargs: started.append("uvicorn"))
    monkeypatch.setattr(cli, "run_gunicorn", lambda *_args, **_kwargs: started.append("gunicorn"))
    return started


@pytest.fixture
def logs_configured_by_run(monkeypatch: pytest.MonkeyPatch) -> list[None]:
    """Each configuration of OPAL's logging ``opal-server run`` makes, recorded.

    Each configuration of OPAL's logging ``opal-server run`` makes, in a
    process where nothing configured it yet; recorded, since a real one would
    replace the log sinks of the test run.
    """
    configured: list[None] = []
    monkeypatch.setattr(opal_common_logger, "_logs_configured", False)
    monkeypatch.setattr(startup_checks, "configure_logs", lambda: configured.append(None))
    return configured


def _start_scopes_server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, scopes: bool) -> None:
    """Keys, no default scope, two workers, the clones under ``tmp_path``, and ``OPAL_SCOPES``.

    Keys, no default scope, two workers (which uvicorn starts again each
    time one stops), the clones under ``tmp_path``, and ``OPAL_SCOPES``.
    """
    _settings(monkeypatch, keys=True, auth_disabled=False, secret=None, repo_url=None)
    monkeypatch.setattr(opal_server_config, "SCOPES", scopes)
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path / "base"))
    monkeypatch.setattr(opal_server_config, "SERVER_WORKER_COUNT", 2)


#: For each check a worker runs on the scope settings: a setting it refuses.
_REFUSED_SCOPE_SETTINGS = [
    pytest.param(validate_git_cli_settings, "SCOPES_GIT_CLI_KILL_GRACE", -1.0, id="git settings"),
    pytest.param(
        validate_source_url_settings,
        "SCOPES_GIT_ALLOWED_HOSTS",
        ["https://git.example.com"],
        id="allowed hosts",
    ),
    pytest.param(
        validate_required_repos,
        "SCOPES_READY_REQUIRED_REPOS",
        [" "],
        id="required repositories",
    ),
    pytest.param(
        validate_missing_scope_settings,
        "SCOPES_MISSING_SCOPE_WEBHOOK_URL",
        _REFUSED_WEBHOOK_URL,
        id="missing scope",
    ),
    pytest.param(
        validate_keep_last_policy_settings,
        "SCOPES_KEEP_LAST_POLICY",
        "redis",
        id="keep last policy",
    ),
    pytest.param(
        validate_record_key_settings,
        "SCOPES_SECRETS_KEY",
        "k1",
        id="scope record key",
    ),
]


@pytest.mark.parametrize(("check", "setting", "value"), _REFUSED_SCOPE_SETTINGS)
def test_opal_server_run_refuses_a_scope_setting_before_the_engine(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    engine_starts: list[str],
    *,
    check: Callable[[], None],
    setting: str,
    value: object,
) -> None:
    """Exit code 1, the check's own message on stderr, and no engine.

    Mutation: without the scope checks in ``run``, or without this check in
    the list ``run`` runs, uvicorn starts.
    """
    monkeypatch.setattr(opal_common_logger, "_logs_configured", True)
    _start_scopes_server(monkeypatch, tmp_path, scopes=True)
    monkeypatch.setattr(opal_server_config, setting, value)
    with pytest.raises(ValueError, match=setting) as refused:
        check()

    result = CliRunner().invoke(cli.app, ["run"])

    assert result.exit_code == 1, result.output
    assert result.stderr == f"{refused.value}\n"
    assert engine_starts == []
    assert "Starting OPAL Server" not in result.stdout


def test_opal_server_run_masks_a_credential_in_the_refusal(
    monkeypatch: pytest.MonkeyPatch, engine_starts: list[str]
) -> None:
    """``opal-server run`` masks a credential in the refusal on stderr.

    The refusal stands in for a check that repeats a setting's URL with
    its credentials; stderr has it masked, as OPAL's log would.

    Mutation: echoing the refusal as the check worded it prints the token.
    """
    token = "glpat-FAKE-CLI-0123456789"
    monkeypatch.setattr(
        cli,
        "server_start_refusal",
        lambda: f"Cannot start: https://oauth2:{token}@gitlab.example.com cannot",
    )

    result = CliRunner().invoke(cli.app, ["run"])

    assert result.exit_code == 1, result.output
    assert result.stderr == "Cannot start: https://***@gitlab.example.com cannot\n"
    assert engine_starts == []


@pytest.mark.parametrize("scopes", [True, False], ids=["scopes", "no scopes"])
def test_opal_server_run_starts_the_engine_when_no_scope_check_refuses(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    engine_starts: list[str],
    logs_configured_by_run: list[None],
    *,
    scopes: bool,
) -> None:
    """With valid scope settings, or without ``OPAL_SCOPES``, the engine starts.

    With valid scope settings the engine starts, after OPAL's logging is
    configured for what the checks log. Without ``OPAL_SCOPES`` no check
    runs: the engine starts with every scope setting above refused, and the
    command configures no logging of its own.
    """
    _start_scopes_server(monkeypatch, tmp_path, scopes=scopes)
    if not scopes:
        for param in _REFUSED_SCOPE_SETTINGS:
            _, setting, value = param.values
            assert isinstance(setting, str)
            monkeypatch.setattr(opal_server_config, setting, value)

    result = CliRunner().invoke(cli.app, ["run"])

    assert result.exit_code == 0, result.output
    assert engine_starts == ["uvicorn"]
    assert len(logs_configured_by_run) == (1 if scopes else 0)


def _scopes_server_env(tmp_path: Path, **settings: str) -> dict[str, str]:
    """A scopes server's environment, as a deployment sets it, with ``settings``.

    A scopes server's environment, as a deployment sets it: keys, no
    default scope, two uvicorn workers, a scope store on a closed port, and
    ``settings``.
    """
    env = keyless_env(
        **key_files(tmp_path),
        OPAL_SCOPES="true",
        OPAL_BASE_DIR=str(tmp_path / "base"),
        OPAL_REDIS_URL=f"redis://127.0.0.1:{free_port()}",
        OPAL_SERVER_WORKER_COUNT="2",
        OPAL_SERVER_HOST="127.0.0.1",
        OPAL_SERVER_BIND_PORT=str(free_port()),
        **settings,
    )
    env.pop("OPAL_POLICY_REPO_URL", None)
    return env


def test_uvicorn_with_two_workers_stops_on_a_refused_scope_setting(tmp_path: Path) -> None:
    """``uvicorn --workers 2`` stops on a refused scope setting: each worker exits with status 3.

    The app started with ``uvicorn --workers 2`` directly, which no check of
    ``opal-server run`` guards: each worker logs the refusal once and exits
    with status 3, which uvicorn's supervisor takes as a failed start, so it
    stops instead of starting the worker again.

    Mutation: without the exit in opal_server.main, a worker ends with a
    Traceback and status 1, and uvicorn starts it again without end.
    """
    env = _scopes_server_env(tmp_path, OPAL_SCOPES_MISSING_SCOPE_WEBHOOK_URL=_REFUSED_WEBHOOK_URL)

    result = run([*_UVICORN, "--port", str(free_port())], env, tmp_path)

    refusals = [line for line in error_lines(result.stderr) if _WEBHOOK_URL_REFUSAL in line]
    assert 1 <= len(refusals) <= 2, result.stderr
    assert "failed to start, stopping the parent process" in result.stderr
    assert "Traceback" not in result.stderr


def test_opal_server_run_stops_on_a_missing_scope_mode_it_cannot_read(tmp_path: Path) -> None:
    """The settings load ends ``opal-server run`` on a missing-scope mode it cannot read.

    The settings load ends the command before any check runs: exit code
    1 and one line, naming the setting and the two modes, with no Traceback.

    Mutation: read as any text, the setting gets past the settings load, and
    the missing-scope check refuses it with a message of its own.
    """
    env = _scopes_server_env(tmp_path, OPAL_SCOPES_MISSING_SCOPE="bogus")

    result = run([*_CLI, "run"], env, tmp_path)

    assert result.returncode == 1, result.stderr
    [named] = [line for line in result.stderr.splitlines() if "OPAL_SCOPES_MISSING_SCOPE" in line]
    assert named.startswith(_UNREADABLE_MODE), result.stderr
    assert "Traceback" not in result.stderr
    assert "Starting OPAL Server" not in result.stdout


def test_opal_server_run_logs_what_the_checks_log_with_opal_log_settings(tmp_path: Path) -> None:
    """What the checks log goes out with OPAL's log settings, in a new interpreter.

    A new interpreter, as a deployment runs it: with two uvicorn workers,
    which would start each other again without end, the command ends at once
    with the check's message. The git settings' WARNING for a shared clone
    goes out as OPAL's log settings say (JSON here), not through loguru's
    default handler.

    Mutation: without the log configuration before the checks, the WARNING
    is a line of plain text.
    """
    env = _scopes_server_env(
        tmp_path,
        OPAL_SCOPES_MISSING_SCOPE_WEBHOOK_URL=_REFUSED_WEBHOOK_URL,
        OPAL_SCOPES_GIT_CLONE_PER_CREDENTIALS="false",
        OPAL_LOG_SERIALIZE="true",
    )

    result = run([*_CLI, "run"], env, tmp_path)

    assert result.returncode == 1, result.stderr
    assert _WEBHOOK_URL_REFUSAL in result.stderr
    assert "Traceback" not in result.stderr
    assert "Starting OPAL Server" not in result.stdout
    records = [
        json.loads(line)["record"] for line in result.stderr.splitlines() if line.startswith("{")
    ]
    warnings = [
        record["message"]
        for record in records
        if record["level"]["name"] == "WARNING"
        and "SCOPES_GIT_CLONE_PER_CREDENTIALS is off" in record["message"]
    ]
    assert len(warnings) == 1, result.stderr


#: Settings on which a start check logs a line and the server starts all the
#: same: the settings, whether the uid has no entry in the user database, and
#: the line.
_LOGGED_START_LINES = [
    pytest.param(
        {"SCOPES_GIT_CLONE_PER_CREDENTIALS": False},
        False,
        "SCOPES_GIT_CLONE_PER_CREDENTIALS is off",
        id="shared clones",
    ),
    pytest.param(
        {"SCOPES_GIT_FETCH_TIMEOUT": 0, "SCOPES_GIT_CLONE_TIMEOUT": None},
        False,
        "SCOPES_GIT_FETCH_TIMEOUT is not positive",
        id="no fetch timeout",
    ),
    pytest.param({}, True, "has no entry in the user database", id="no user entry"),
    pytest.param(
        {
            "SCOPES_MISSING_SCOPE_WEBHOOK_URL": "http://backend.example.test/hook",
            "SCOPES_MISSING_SCOPE_WEBHOOK_TOKEN": "hook-token",
        },
        False,
        "WEBHOOK_URL (http://backend.example.test) is http://",
        id="webhook token over http",
    ),
]


def _no_user_entry(uid: int) -> Never:
    msg = f"getpwuid(): uid not found: {uid}"
    raise KeyError(msg)


def _start_checks_that_log(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    settings: dict[str, object],
    *,
    no_user_entry: bool,
) -> None:
    """A scopes server whose start checks pass on ``settings`` and log a line for them.

    A scopes server whose start checks pass on ``settings`` and log a line
    for them; with ``no_user_entry``, under a uid with no entry in the user
    database.
    """
    _start_scopes_server(monkeypatch, tmp_path, scopes=True)
    for name, value in settings.items():
        monkeypatch.setattr(opal_server_config, name, value)
    if no_user_entry:
        monkeypatch.setattr(git_cli.pwd, "getpwuid", _no_user_entry)


def _logged(logs: CapturedRecords, line: str) -> list[str]:
    return [
        record["message"]
        for record in logs.emitted
        if record["level"].name in ("WARNING", "ERROR") and line in record["message"]
    ]


@pytest.mark.parametrize(("settings", "no_user_entry", "line"), _LOGGED_START_LINES)
def test_a_start_check_logs_its_line_once_per_process(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    settings: dict[str, object],
    no_user_entry: bool,
    line: str,
) -> None:
    """A start check logs its line once per process.

    ``opal-server run`` with one worker checks the scope settings, and the
    worker it starts in its own process checks them again: the line is
    logged once. A worker forked after the checks is another process, which
    logs it once more.

    Mutation: without the process's record of the line, the second check
    logs it again.
    """
    _start_checks_that_log(monkeypatch, tmp_path, settings, no_user_entry=no_user_entry)

    with capture_records() as in_run_and_worker:
        startup_checks.check_scopes_settings()
        startup_checks.check_scopes_settings()
    forked_pid = os.getpid() + 1
    monkeypatch.setattr(os, "getpid", lambda: forked_pid)
    with capture_records() as in_forked_worker:
        startup_checks.check_scopes_settings()
        startup_checks.check_scopes_settings()

    assert len(_logged(in_run_and_worker, line)) == 1, _logged(in_run_and_worker, line)
    assert len(_logged(in_forked_worker, line)) == 1, _logged(in_forked_worker, line)


def test_a_refused_scope_setting_is_refused_by_every_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A line logged once spares the line only: each check still refuses what it refuses.

    A line logged once spares the line only: each check after it still
    refuses a setting it refuses, here the record key, which the last
    check reads.

    Mutation: skipping the checks a process already ran lets the second
    start go on with the refused setting.
    """
    for param in _LOGGED_START_LINES:
        settings, no_user_entry, _ = param.values
        assert isinstance(settings, dict)
        assert isinstance(no_user_entry, bool)
        _start_checks_that_log(monkeypatch, tmp_path, settings, no_user_entry=no_user_entry)
    monkeypatch.setattr(opal_server_config, "SCOPES_SECRETS_KEY", "k1")

    with capture_records() as logs:
        for _ in range(2):
            with pytest.raises(ValueError, match="SCOPES_SECRETS_KEY"):
                startup_checks.check_scopes_settings()

    for param in _LOGGED_START_LINES:
        line = param.values[2]
        assert isinstance(line, str)
        assert len(_logged(logs, line)) == 1, _logged(logs, line)
