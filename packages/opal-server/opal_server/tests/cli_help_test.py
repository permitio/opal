"""`opal-server run --help` prints the command's help and exits 0.

It names uvicorn as the default engine.

OPAL_WS_LOCAL_URL and OPAL_WS_TOKEN are gone: only two functions that
nothing called read them. The server takes no option for them, and one
whose environment still sets them starts all the same.
"""

import json
import os
import re
import subprocess
import sys

import pytest

#: The escapes that colour text: typer colours its help where it forces a
#: terminal, as with GITHUB_ACTIONS, FORCE_COLOR or PY_COLORS set.
COLOUR = re.compile(r"\x1b\[[0-9;]*m")
_CLI = [sys.executable, "-c", "from opal_server.cli import cli; cli()"]
#: Settings nothing in opal-server read, removed in 0.10.0.
REMOVED = ("OPAL_WS_LOCAL_URL", "OPAL_WS_TOKEN")


def _cli(*args: str, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603  # the test's own opal-server CLI in this interpreter
        [*_CLI, *args],
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, **env},
    )


def test_run_help_exits_zero_without_a_traceback() -> None:
    result = _cli("run", "--help")

    assert result.returncode == 0, result.stderr
    help_text = COLOUR.sub("", result.stdout)
    assert "--engine-type" in help_text
    assert "[default: uvicorn]" in help_text
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize("variable", REMOVED)
def test_a_removed_setting_is_no_option(variable: str) -> None:
    option = "--" + variable.removeprefix("OPAL_").lower().replace("_", "-")

    result = _cli("--help")

    assert result.returncode == 0, result.stderr
    assert re.search(rf"{re.escape(option)}\b", COLOUR.sub("", result.stdout)) is None


def test_settings_load_with_the_removed_variables_still_set() -> None:
    """A deployment that still sets them is not stopped: the values are ignored."""
    result = _cli("print-config", **dict.fromkeys(REMOVED, "left-over"))

    assert result.returncode == 0, result.stderr
    printed = set()
    decoder = json.JSONDecoder()
    text = result.stdout[result.stdout.index("{") :]
    while text:
        config, end = decoder.raw_decode(text)
        printed |= set(config)
        text = text[end:].lstrip()
    assert printed, result.stdout
    assert not printed & {*REMOVED, *(n.removeprefix("OPAL_") for n in REMOVED)}
