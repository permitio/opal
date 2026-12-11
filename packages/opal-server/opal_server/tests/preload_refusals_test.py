"""A scopes server that may not start for its keys or its webhook secret
refuses before the scope preload reads or clones a scope.

The images run gunicorn, whose master runs ``preload_scopes()``
(``scripts/gunicorn_conf.py``, ``when_ready``) before any worker exists.
The preload refuses as a worker would, before it reads a scope, clones one
or configures the metrics: without ``OPAL_AUTH_PUBLIC_KEY`` and without
``OPAL_AUTH_DISABLED=true`` (auth_required_at_start_test.py), and, with
authentication on, a git policy source and ``OPAL_POLICY_REPO_URL`` (the
default scope, which ``POST /webhook`` refreshes with every other scope), with
a webhook secret missing or shorter than 16 characters
(webhook_secret_required_test.py). Each refusal has a worker's text and is
logged at ERROR. With either opt-out, or without ``OPAL_POLICY_REPO_URL``,
the preload goes on as before.

The scope store and the git ops are recorded; the ops still run, on a
local origin.
"""

from dataclasses import dataclass, field
from typing import Iterator, List, Optional

import opal_server.scopes.task as task_module
import pytest
from opal_common import logger as opal_common_logger
from opal_common.authentication.startup_check import SERVER_KEY_SETTINGS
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
from opal_common.tests.log_capture import capture_records
from opal_server import git_fetcher
from opal_server.config import PolicySourceTypes, opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.tests.scoped_topic_subscriptions_test import PRIVATE_KEY
from opal_server.tests.webhook_secret_required_test import REPO_URL, key_files

_NO_KEY = "Cannot start: OPAL_AUTH_PUBLIC_KEY is not set"
_WEAK_SECRET = "Cannot start: OPAL_POLICY_REPO_WEBHOOK_SECRET is"
_PRELOADING = "Preloading repo clones for scopes"
_STRONG_SECRET = "w" * 16
_SHORT_SECRET = "w" * 5


@dataclass
class _Recorded:
    """What a preload used: the scope stores it made, the scope reads, the
    clones and fetches it ran (by URL), and the metrics configurations."""

    stores: int = 0
    reads: List[str] = field(default_factory=list)
    clones: List[str] = field(default_factory=list)
    fetches: List[str] = field(default_factory=list)
    metrics_configured: int = 0


@pytest.fixture
def recorded(monkeypatch, tmp_path, git_origin, no_redis) -> Iterator[_Recorded]:
    """A preload in scopes mode over one scope on ``git_origin``, with
    logging already configured (as ``when_ready`` leaves it), and what it
    uses recorded."""
    seen = _Recorded()
    scope = Scope(
        scope_id="s1",
        policy=GitPolicyScopeSource(
            source_type="git", url=git_origin.url, branch="master", auth=NoAuthData()
        ),
    )

    class _Store:
        def __init__(self, db) -> None:
            seen.stores += 1

        async def all(self):
            seen.reads.append("all")
            return [scope]

        async def get(self, scope_id):
            seen.reads.append(scope_id)
            return scope

    def configure_server_metrics() -> None:
        seen.metrics_configured += 1

    real_cli_clone = git_fetcher.cli_clone
    real_cli_fetch = git_fetcher.cli_fetch

    async def cli_clone(url, *args, **kwargs):
        seen.clones.append(url)
        return await real_cli_clone(url, *args, **kwargs)

    async def cli_fetch(repo_path, remote, source, **kwargs):
        seen.fetches.append(source.url)
        return await real_cli_fetch(repo_path, remote, source, **kwargs)

    monkeypatch.setattr(opal_common_logger, "_logs_configured", True)
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path / "base"))
    monkeypatch.setattr(task_module, "ScopeRepository", _Store)
    monkeypatch.setattr(
        task_module, "configure_server_metrics", configure_server_metrics
    )
    monkeypatch.setattr(git_fetcher, "cli_clone", cli_clone)
    monkeypatch.setattr(git_fetcher, "cli_fetch", cli_fetch)
    yield seen
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()


def _settings(
    monkeypatch,
    *,
    keys: bool,
    auth_disabled: bool,
    secret: Optional[str],
    required: bool = True,
    repo_url: Optional[str] = REPO_URL,
) -> None:
    """The server's keys (or none), ``OPAL_AUTH_DISABLED``, and a git policy
    source with this webhook secret, which ``required`` says must be strong,
    and this ``OPAL_POLICY_REPO_URL``."""
    monkeypatch.setattr(
        opal_server_config, "AUTH_PRIVATE_KEY", PRIVATE_KEY if keys else None
    )
    monkeypatch.setattr(
        opal_common_config,
        "AUTH_PUBLIC_KEY",
        PRIVATE_KEY.public_key() if keys else None,
    )
    monkeypatch.setattr(opal_common_config, "AUTH_DISABLED", auth_disabled)
    monkeypatch.setattr(opal_server_config, "POLICY_SOURCE_TYPE", PolicySourceTypes.Git)
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", repo_url)
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_WEBHOOK_SECRET", secret)
    monkeypatch.setattr(
        opal_server_config, "POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET", required
    )


@pytest.mark.parametrize(
    "settings, refusal",
    [
        ({"keys": False, "auth_disabled": False, "secret": _STRONG_SECRET}, _NO_KEY),
        ({"keys": True, "auth_disabled": False, "secret": _SHORT_SECRET}, _WEAK_SECRET),
        ({"keys": True, "auth_disabled": False, "secret": None}, _WEAK_SECRET),
    ],
    ids=["no keys", "5-character secret", "no secret"],
)
def test_the_preload_refuses_before_it_reads_or_clones_a_scope(
    recorded, monkeypatch, settings, refusal
):
    """Mutation: the refusals after the sync, or not in the preload at all,
    let the preload read and clone the scope first."""
    _settings(monkeypatch, **settings)

    with capture_records() as logs, pytest.raises(ValueError) as refused:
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
    recorded, monkeypatch, git_origin, settings
):
    _settings(monkeypatch, **settings)

    with capture_records() as logs:
        task_module.ScopesPolicyWatcherTask.preload_scopes()

    assert [r for r in logs.emitted if r["level"].name == "ERROR"] == []
    assert recorded.clones == [git_origin.url]
    assert recorded.metrics_configured == 1


def test_the_preload_logs_no_webhook_warning_of_its_own(recorded, monkeypatch):
    """The workers that serve ``POST /webhook`` warn about a weak secret; the
    preload only refuses, so the master's log says no more than before."""
    _settings(monkeypatch, keys=True, auth_disabled=False, secret=None, required=False)

    with capture_records() as logs:
        task_module.ScopesPolicyWatcherTask.preload_scopes()

    assert [r for r in logs.emitted if "/webhook" in r["message"]] == []


@pytest.mark.parametrize(
    "keys, refusal",
    [(False, _NO_KEY), (True, _WEAK_SECRET)],
    ids=["no keys", "short secret"],
)
def test_under_gunicorn_the_master_refuses_before_the_preload(keys, refusal, tmp_path):
    """The images' engine, with scopes on: the master stops with the refusal
    in its log, and never starts the preload (whose scope store here, a
    Redis on a closed port, would fail it with another error)."""
    port = str(free_port())
    settings = {
        "OPAL_SCOPES": "true",
        "OPAL_BASE_DIR": str(tmp_path / "base"),
        "OPAL_REDIS_URL": f"redis://127.0.0.1:{free_port()}",
        "OPAL_POLICY_REPO_URL": REPO_URL,
        "OPAL_POLICY_REPO_WEBHOOK_SECRET": _SHORT_SECRET,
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

    assert result.returncode != 0, result.stderr
    assert [line for line in error_lines(result.stderr) if refusal in line], (
        result.stderr
    )
    assert _PRELOADING not in result.stderr
