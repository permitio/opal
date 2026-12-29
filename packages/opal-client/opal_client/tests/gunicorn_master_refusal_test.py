"""Under gunicorn, a client setting a worker would refuse stops gunicorn's master.

It stops it before any worker exists: the refusal logged once, with no Traceback,
and exit code 3.

``scripts/gunicorn_conf.py`` (``when_ready``) runs in the master the checks
``opal-client run`` runs before it starts an engine. In the workers, each
would log the refusal, once per worker, before gunicorn stopped on the first
one's exit code. A settings model that does not take the value it was given
stops the master too, as any setting it cannot read does: with one line and
exit code 1. The client image installs opal-client without opal-server.
"""

import subprocess
from pathlib import Path

import pytest
from opal_client.tests.gunicorn_unreadable_boolean_test import _without_opal_server
from opal_common.tests.keyless_start import (
    REPO_ROOT,
    error_lines,
    free_port,
    keyless_env,
    run,
)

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


def _run_gunicorn(tmp_path: Path, **settings: str) -> subprocess.CompletedProcess[str]:
    """The client image's start with four workers, which must end by itself."""
    env = keyless_env(**settings)
    env["PYTHONPATH"] = _without_opal_server(tmp_path / "without-opal-server")
    bind = ["-b", f"127.0.0.1:{free_port()}", "opal_client.main:app"]
    return run([*_GUNICORN, *bind], env, tmp_path)


@pytest.mark.parametrize(
    ("settings", "refusal"),
    [
        pytest.param({}, "Cannot start: OPAL_AUTH_PUBLIC_KEY is not set", id="no key"),
        pytest.param(
            {"OPAL_AUTH_DISABLED": "true", "OPAL_AUTH_REVOKED_TOKEN_IDS": "[1"},
            "Cannot start: OPAL_AUTH_REVOKED_TOKEN_IDS starts with '[' but is not a JSON list",
            id="revoked token ids",
        ),
    ],
)
def test_gunicorn_with_four_workers_logs_a_client_refusal_once(
    tmp_path: Path, settings: dict[str, str], refusal: str
) -> None:
    """Mutation: without the client's checks in ``when_ready``, each of the four workers logs.

    Each logs the refusal.
    """
    result = _run_gunicorn(tmp_path, **settings)

    assert result.returncode == 3, result.stderr
    refusals = [line for line in error_lines(result.stderr) if refusal in line]
    assert len(refusals) == 1, result.stderr
    assert "Booting worker" not in result.stderr
    assert "Traceback" not in result.stderr


def test_gunicorn_with_four_workers_ends_once_on_a_settings_model(tmp_path: Path) -> None:
    """The master ends before it starts a worker, so no exit code makes it start one again.

    Mutation: without the client's settings read in ``when_ready``, the workers read them.
    """
    result = _run_gunicorn(
        tmp_path, OPAL_AUTH_DISABLED="true", OPAL_INLINE_OPA_CONFIG='{"addr": 5}'
    )

    assert result.returncode == 1, result.stderr
    refusal = "Configuration error: OPAL_INLINE_OPA_CONFIG does not fit its settings model: "
    assert result.stderr.count(refusal) == 1, result.stderr
    assert "Booting worker" not in result.stderr
    assert "Traceback" not in result.stderr
