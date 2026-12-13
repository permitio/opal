"""opal-client started with ``uvicorn --workers 2`` directly stops on a
setting it cannot use.

A worker that cannot read one of its settings, or whose settings model takes
no value it was given, ends with exit status 3, the error written once and
with no Traceback: uvicorn's supervisor (0.54 and later) then stops instead of
starting the worker again, which it does without end on any other status.
``opal-client run`` reads the settings before it starts uvicorn, and
gunicorn's master before it starts a worker; uvicorn run directly has
neither.

Not yet: importing ``opal_client.main`` imports the package first, and
``opal_client/__init__.py`` imports ``OpalClient``, which reads the client's
settings before ``opal_client.main`` can stop on them.
"""

import subprocess

import pytest
from opal_common.tests.keyless_start import free_port, keyless_env, run


@pytest.mark.xfail(
    raises=subprocess.TimeoutExpired,
    strict=True,
    reason="opal_client/__init__.py reads the settings before opal_client.main",
)
@pytest.mark.parametrize(
    "setting, value, error",
    [
        pytest.param(
            "OPAL_INLINE_OPA_ENABLED",
            "maybe",
            "Configuration error: OPAL_INLINE_OPA_ENABLED='maybe' is not a boolean",
            id="client boolean",
        ),
        pytest.param(
            "OPAL_INLINE_OPA_CONFIG",
            '{"addr": 5}',
            "Cannot start: Failed parsing config key OPAL_INLINE_OPA_CONFIG",
            id="settings model",
        ),
    ],
)
def test_uvicorn_with_two_workers_stops_on_a_setting_the_client_cannot_use(
    setting, value, error, tmp_path
):
    """Mutation: with the client's import outside the exit in
    opal_client.main, or without that exit for a setting it cannot read, a
    worker exits with status 1 and uvicorn starts it again until the run
    times out."""
    env = keyless_env(OPAL_AUTH_DISABLED="true", **{setting: value})
    engine = ["-m", "uvicorn", "opal_client.main:app", "--workers", "2"]

    result = run([*engine, "--port", str(free_port())], env, tmp_path)

    assert 1 <= result.stderr.count(error) <= 2, result.stderr
    assert "failed to start, stopping the parent process" in result.stderr
    assert "Traceback" not in result.stderr
