"""opal-server started with ``uvicorn --workers 2`` directly stops on a setting it cannot use.

A worker that cannot read one of its settings, or whose settings model takes
no value it was given, ends with exit status 3, the error written once and
with no Traceback: uvicorn's supervisor (0.54 and later) then stops instead of
starting the worker again, which it does without end on any other status.
``opal-server run`` reads the settings before it starts uvicorn, and
gunicorn's master before it starts a worker; uvicorn run directly has
neither.
"""

from typing import TYPE_CHECKING

import pytest
from opal_common.tests.keyless_start import free_port, keyless_env, run

if TYPE_CHECKING:
    from pathlib import Path

#: ``topics`` is a list in the settings model.
_DATA_SOURCES_TOPICS_NOT_A_LIST = (
    '{"config": {"entries": [{"url": "http://localhost:1", "topics": 5}]}}'
)


@pytest.mark.parametrize(
    ("setting", "value", "error"),
    [
        pytest.param(
            "OPAL_SCOPES",
            "maybe",
            "Configuration error: OPAL_SCOPES='maybe' is not a boolean",
            id="server boolean",
        ),
        pytest.param(
            "OPAL_LOG_COLORIZE",
            "maybe",
            "Configuration error: OPAL_LOG_COLORIZE='maybe' is not a boolean",
            id="log boolean",
        ),
        pytest.param(
            "OPAL_SCOPES_MISSING_SCOPE",
            "bogus",
            "Configuration error: OPAL_SCOPES_MISSING_SCOPE='bogus' is not one of "
            "default, not_found",
            id="missing-scope mode",
        ),
        pytest.param(
            "OPAL_DATA_CONFIG_SOURCES",
            _DATA_SOURCES_TOPICS_NOT_A_LIST,
            "Cannot start: Failed parsing config key OPAL_DATA_CONFIG_SOURCES",
            id="settings model",
        ),
    ],
)
def test_uvicorn_with_two_workers_stops_on_a_setting_the_server_cannot_use(
    setting: str, value: str, error: str, tmp_path: Path
) -> None:
    """A worker stops uvicorn's supervisor on a setting it cannot use.

    Mutation: without the exit in opal_server.main for a setting it cannot
    read, a worker exits with status 1 and uvicorn starts it again until the
    run times out; without OPAL's logging configured before a settings
    model's error is logged, loguru's default handler adds its Traceback.
    """
    env = keyless_env(OPAL_AUTH_DISABLED="true", **{setting: value})
    engine = ["-m", "uvicorn", "opal_server.main:app", "--workers", "2"]

    result = run([*engine, "--port", str(free_port())], env, tmp_path)

    assert 1 <= result.stderr.count(error) <= 2, result.stderr
    assert "failed to start, stopping the parent process" in result.stderr
    assert "Traceback" not in result.stderr
