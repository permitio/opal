"""`opal-client run --help` prints the command's help and exits 0, and names
uvicorn as the default engine, which `opal-client run` with no --engine-type
starts."""

import re
import subprocess
import sys

import uvicorn
from opal_client import cli
from opal_common import corn_utils
from typer.testing import CliRunner

#: The escapes that colour text: typer colours its help where it forces a
#: terminal, as with GITHUB_ACTIONS, FORCE_COLOR or PY_COLORS set.
COLOUR = re.compile(r"\x1b\[[0-9;]*m")


def _run_help() -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", "from opal_client.cli import cli; cli()"]
        + ["run", "--help"],
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_run_help_exits_zero_without_a_traceback():
    result = _run_help()

    assert result.returncode == 0, result.stderr
    assert "--engine-type" in COLOUR.sub("", result.stdout)
    assert "Traceback" not in result.stderr


def test_run_help_names_uvicorn_as_the_default_engine():
    result = _run_help()

    assert result.returncode == 0, result.stderr
    assert "[default: uvicorn]" in COLOUR.sub("", result.stdout)


def test_no_engine_type_starts_uvicorn(monkeypatch):
    """uvicorn.run and run_gunicorn are replaced: they would start the
    client."""
    uvicorn_apps, gunicorn_starts = [], []
    monkeypatch.setattr(
        uvicorn, "run", lambda app_path, **options: uvicorn_apps.append(app_path)
    )
    monkeypatch.setattr(
        corn_utils, "run_gunicorn", lambda *args, **kwargs: gunicorn_starts.append(args)
    )

    result = CliRunner().invoke(cli.app, ["run"])

    assert result.exit_code == 0, result.output
    assert "-- Starting OPAL client (with uvicorn) --" in result.output
    assert uvicorn_apps == ["opal_client.main:app"]
    assert gunicorn_starts == []
