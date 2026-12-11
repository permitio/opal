"""`opal-server run --help` prints the command's help and exits 0, and names
uvicorn as the default engine."""

import re
import subprocess
import sys

#: The escapes that colour text: typer colours its help where it forces a
#: terminal, as with GITHUB_ACTIONS, FORCE_COLOR or PY_COLORS set.
COLOUR = re.compile(r"\x1b\[[0-9;]*m")


def _run_help() -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", "from opal_server.cli import cli; cli()"]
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
