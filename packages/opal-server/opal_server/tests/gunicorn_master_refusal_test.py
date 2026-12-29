"""Under gunicorn, a server setting a worker would refuse stops the master first.

Under gunicorn, a server setting a worker would refuse stops gunicorn's
master before any worker exists, in every mode: the refusal logged once,
with no Traceback, and exit code 3.

``scripts/gunicorn_conf.py`` (``when_ready``) runs in the master the checks
``opal-server run`` runs before it starts an engine; in scopes mode the scope
preload runs them (preload_refusals_test.py). In the workers, each would log
the refusal, once per worker, before gunicorn stopped on the first one's
exit code. A settings model that does not take the value it was given stops
the master too, as any setting it cannot read does: with one line and exit
code 1. The server image installs opal-server without opal-client.
"""

import json
import os
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from opal_common.tests.keyless_start import (
    REPO_ROOT,
    error_lines,
    free_port,
    keyless_env,
    run,
)
from opal_server.tests.webhook_secret_required_test import REPO_URL, key_files

_GUNICORN = [
    "-m",
    "gunicorn",
    "-k",
    "uvicorn_worker.UvicornWorker",
    "-c",
    str(REPO_ROOT / "scripts" / "gunicorn_conf.py"),
    "--workers",
    "4",
]
_STRONG_SECRET = "w" * 16


def _without_opal_client(directory: Path) -> str:
    """A PYTHONPATH on which ``opal_client`` cannot be imported, as in the server image.

    It is ``directory``, which hides it, then this process's PYTHONPATH.
    """
    package = directory / "opal_client"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(
        "raise ModuleNotFoundError(\"No module named 'opal_client'\", name='opal_client')\n"
    )
    return os.pathsep.join(filter(None, [str(directory), os.environ.get("PYTHONPATH")]))


def _no_key(tmp_path: Path) -> dict[str, str]:
    """No key, in the server image.

    Where opal-client is installed too, the master's client check runs first and refuses a missing
    key in its own words, before the server's check.
    """
    return {"PYTHONPATH": _without_opal_client(tmp_path / "without-opal-client")}


def _weak_webhook_secret(tmp_path: Path) -> dict[str, str]:
    return {
        **key_files(tmp_path),
        "OPAL_POLICY_REPO_URL": REPO_URL,
        "OPAL_POLICY_REPO_WEBHOOK_SECRET": "w" * 5,
    }


def _unreadable_known_hosts(tmp_path: Path) -> dict[str, str]:
    return {
        **key_files(tmp_path),
        "OPAL_POLICY_REPO_URL": "git@git.example.test:org/policy.git",
        "OPAL_POLICY_REPO_WEBHOOK_SECRET": _STRONG_SECRET,
        "OPAL_GIT_SSH_KNOWN_HOSTS": str(tmp_path / "known_hosts"),
    }


def _run_gunicorn(tmp_path: Path, settings: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """The server's start with four workers, outside scopes mode; it must end by itself."""
    env = keyless_env(**settings)
    env.pop("OPAL_SCOPES", None)
    bind = ["-b", f"127.0.0.1:{free_port()}", "opal_server.main:app"]
    return run([*_GUNICORN, *bind], env, tmp_path)


@pytest.mark.parametrize(
    ("settings", "refusal"),
    [
        pytest.param(
            _no_key,
            "Cannot start: OPAL_AUTH_PUBLIC_KEY is not set, so anyone who can reach "
            "the API could use it without a token. Set OPAL_AUTH_PRIVATE_KEY and "
            "OPAL_AUTH_PUBLIC_KEY to require tokens",
            id="no key",
        ),
        pytest.param(
            _weak_webhook_secret,
            "Cannot start: OPAL_POLICY_REPO_WEBHOOK_SECRET is shorter",
            id="webhook secret",
        ),
        pytest.param(
            _unreadable_known_hosts,
            "Cannot start with this policy repository: GIT_SSH_KNOWN_HOSTS=",
            id="policy repository ssh",
        ),
    ],
)
def test_gunicorn_with_four_workers_outside_scopes_logs_a_refusal_once(
    settings: Callable[[Path], dict[str, str]], refusal: str, tmp_path: Path
) -> None:
    """Gunicorn with four workers, outside scopes mode, logs a refusal once.

    Mutation: without the checks in ``when_ready``, each of the four
    workers logs the refusal.
    """
    result = _run_gunicorn(tmp_path, settings(tmp_path))

    assert result.returncode == 3, result.stderr
    refusals = [line for line in error_lines(result.stderr) if refusal in line]
    assert len(refusals) == 1, result.stderr
    assert "Booting worker" not in result.stderr
    assert "Traceback" not in result.stderr


def test_gunicorn_with_four_workers_ends_once_on_a_settings_model(tmp_path: Path) -> None:
    """The master ends before it starts a worker, so no exit code makes it start one again.

    The error shows none of the setting's value, which holds credentials.

    Mutation: without the server's settings read in ``when_ready``, the workers read them.
    """
    secret = "FAKE-TOKEN-123"
    topics_not_a_list = {
        "url": f"https://user:{secret}@data.example.test/all?token={secret}",
        "topics": 5,
        "config": {"headers": {"Authorization": f"Bearer {secret}"}},
    }
    settings = {
        "OPAL_AUTH_DISABLED": "true",
        "OPAL_DATA_CONFIG_SOURCES": json.dumps({"config": {"entries": [topics_not_a_list]}}),
    }

    result = _run_gunicorn(tmp_path, settings)

    assert result.returncode == 1, result.stderr
    refusal = "Configuration error: OPAL_DATA_CONFIG_SOURCES does not fit its settings model: "
    assert result.stderr.count(refusal) == 1, result.stderr
    assert secret not in result.stdout + result.stderr
    assert "Booting worker" not in result.stderr
    assert "Traceback" not in result.stderr
