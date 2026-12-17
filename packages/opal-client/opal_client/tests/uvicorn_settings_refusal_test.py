"""opal-client started with ``uvicorn --workers 2`` directly stops on a setting it cannot use.

A worker that cannot read one of its settings, or whose settings model takes
no value it was given, ends with exit status 3, the error written once and
with no Traceback: uvicorn's supervisor (0.54 and later) then stops instead of
starting the worker again, which it does without end on any other status.
``opal-client run`` reads the settings before it starts uvicorn, and
gunicorn's master before it starts a worker; uvicorn run directly has
neither.

Importing ``opal_client.main`` imports the package first, so importing the
package reads no setting: it imports ``OpalClient`` when the name is first
read.
"""

from typing import TYPE_CHECKING

import opal_client
import pytest
from opal_client.client import OpalClient
from opal_common.tests.keyless_start import free_port, keyless_env, run

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize(
    ("setting", "value", "error"),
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
    setting: str, value: str, error: str, tmp_path: Path
) -> None:
    """Mutation: a worker exits with status 1 and uvicorn starts it again until the run times out.

    That is with the client's import outside the exit in opal_client.main, without that exit
    for a setting it cannot read, or with the package importing OpalClient when it is imported.
    """
    env = keyless_env(OPAL_AUTH_DISABLED="true", **{setting: value})
    engine = ["-m", "uvicorn", "opal_client.main:app", "--workers", "2"]

    result = run([*engine, "--port", str(free_port())], env, tmp_path)

    assert 1 <= result.stderr.count(error) <= 2, result.stderr
    assert "failed to start, stopping the parent process" in result.stderr
    assert "Traceback" not in result.stderr


def test_importing_the_package_reads_no_setting(tmp_path: Path) -> None:
    """Mutation: importing OpalClient in opal_client/__init__.py reads the client's settings.

    The import then fails on the one it cannot read.
    """
    env = keyless_env(OPAL_INLINE_OPA_ENABLED="maybe")

    result = run(["-c", "import opal_client"], env, tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stderr == ""


def test_the_package_gives_the_client_class() -> None:
    """Mutation: a package without the name fails this import."""
    from opal_client import OpalClient as PackageOpalClient  # noqa: PLC0415  # the import is under test

    assert PackageOpalClient is OpalClient


def test_the_package_has_no_other_name() -> None:
    """Mutation: a package that answers any name with OpalClient raises no AttributeError here."""
    with pytest.raises(AttributeError, match="nothing"):
        _ = opal_client.nothing
