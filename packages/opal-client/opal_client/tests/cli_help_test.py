"""`opal-client run --help` prints the command's help and exits 0."""

import re
import subprocess
import sys

#: The escapes that colour text: typer colours its help where it forces a
#: terminal, as with GITHUB_ACTIONS, FORCE_COLOR or PY_COLORS set.
COLOUR = re.compile(r"\x1b\[[0-9;]*m")


def test_run_help_exits_zero_without_a_traceback():
    result = subprocess.run(
        [sys.executable, "-c", "from opal_client.cli import cli; cli()"]
        + ["run", "--help"],
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr
    assert "--engine-type" in COLOUR.sub("", result.stdout)
    assert "Traceback" not in result.stderr
