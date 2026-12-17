"""opal-client under gunicorn stops at start on a boolean setting it cannot read.

A boolean setting whose value is none of the accepted spellings ends the
process that reads it, with an error naming the setting. In a gunicorn
worker that would end only the worker, with exit code 1, and gunicorn would
start another one without end: it gives up only on its own boot-error and
app-load-error exit codes. So ``scripts/gunicorn_conf.py`` reads the client's
settings in the master, as it reads the server's, and gunicorn exits with
the error before it starts a worker.

The client image installs opal-client without opal-server; a development
install has both.
"""

import os
from typing import TYPE_CHECKING

import pytest
from opal_common.tests.keyless_start import REPO_ROOT, free_port, keyless_env, run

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
    "1",
]


def _without_opal_server(directory: Path) -> str:
    """A PYTHONPATH on which ``opal_server`` cannot be imported, as in the client image.

    That is ``directory``, which hides it, then this process's PYTHONPATH.
    """
    package = directory / "opal_server"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(
        "raise ModuleNotFoundError(\"No module named 'opal_server'\", name='opal_server')\n"
    )
    return os.pathsep.join(filter(None, [str(directory), os.environ.get("PYTHONPATH")]))


@pytest.mark.parametrize(
    ("image", "name", "value"),
    [
        ("client image", "OPAL_AUTH_REQUIRE_EXP", "ture"),  # codespell:ignore ture
        ("client image", "OPAL_INLINE_OPA_ENABLED", "maybe"),
        ("all packages", "OPAL_INLINE_OPA_ENABLED", "maybe"),
    ],
)
def test_the_master_exits_with_the_error_before_any_worker(
    image: str, name: str, value: str, tmp_path: Path
) -> None:
    """Mutation: without the client's settings read in the master, the run never ends.

    gunicorn starts a worker again each time one exits.
    """
    env = keyless_env(OPAL_AUTH_DISABLED="true", **{name: value})
    if image == "client image":
        env["PYTHONPATH"] = _without_opal_server(tmp_path / "without-opal-server")
        assert run(["-c", "import opal_server"], env, tmp_path).returncode == 1
    bind = ["-b", f"127.0.0.1:{free_port()}", "opal_client.main:app"]

    result = run([*_GUNICORN, *bind], env, tmp_path)

    assert result.returncode == 1, result.stderr
    assert f"Configuration error: {name}={value!r} is not a boolean" in result.stderr
    assert "Booting worker" not in result.stderr
