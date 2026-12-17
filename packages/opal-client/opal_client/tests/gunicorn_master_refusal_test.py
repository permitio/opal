"""Under gunicorn, a client setting a worker would refuse stops gunicorn's master.

It stops it before any worker exists: the refusal logged once, with no Traceback,
and exit code 3.

``scripts/gunicorn_conf.py`` (``when_ready``) runs in the master the checks
``opal-client run`` runs before it starts an engine. In the workers, each
would log the refusal, once per worker, before gunicorn stopped on the first
one's exit code. A settings model that takes no value it was given stops the
master the same way. The client image installs opal-client without
opal-server.
"""

from typing import TYPE_CHECKING

import pytest
from opal_client.tests.gunicorn_unreadable_boolean_test import _without_opal_server
from opal_common.tests.keyless_start import (
    REPO_ROOT,
    error_lines,
    free_port,
    keyless_env,
    run,
)

if TYPE_CHECKING:
    from pathlib import Path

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


@pytest.mark.parametrize(
    ("settings", "refusal"),
    [
        pytest.param({}, "Cannot start: OPAL_AUTH_PUBLIC_KEY is not set", id="no key"),
        pytest.param(
            {"OPAL_AUTH_DISABLED": "true", "OPAL_INLINE_OPA_CONFIG": '{"addr": 5}'},
            "Cannot start: Failed parsing config key OPAL_INLINE_OPA_CONFIG",
            id="settings model",
        ),
    ],
)
def test_gunicorn_with_four_workers_logs_a_client_refusal_once(
    settings: dict[str, str], refusal: str, tmp_path: Path
) -> None:
    """Mutation: without the client's checks in ``when_ready``, each of the four workers logs.

    Each logs the refusal; without the exit on the settings model's error there, the master
    ends with a Traceback and exit code 1.
    """
    env = keyless_env(**settings)
    env["PYTHONPATH"] = _without_opal_server(tmp_path / "without-opal-server")
    bind = ["-b", f"127.0.0.1:{free_port()}", "opal_client.main:app"]

    result = run([*_GUNICORN, *bind], env, tmp_path)

    assert result.returncode == 3, result.stderr
    refusals = [line for line in error_lines(result.stderr) if refusal in line]
    assert len(refusals) == 1, result.stderr
    assert "Booting worker" not in result.stderr
    assert "Traceback" not in result.stderr
