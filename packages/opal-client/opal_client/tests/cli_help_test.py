"""`opal-client run --help` prints the command's help and exits 0, and names uvicorn the default.

It names uvicorn as the default engine, which `opal-client run` with no --engine-type
starts.

OPAL_DEFAULT_DATA_URL is gone: only a call that nothing made read it. The
client takes no option for it, and one whose environment still sets it
starts all the same.
"""

import json
import os
import re
import subprocess
import sys

import pytest
import uvicorn
from opal_client import cli
from opal_common import corn_utils
from typer.testing import CliRunner

#: The escapes that colour text: typer colours its help where it forces a
#: terminal, as with GITHUB_ACTIONS, FORCE_COLOR or PY_COLORS set.
COLOUR = re.compile(r"\x1b\[[0-9;]*m")
_CLI = [sys.executable, "-c", "from opal_client.cli import cli; cli()"]
#: Settings nothing in opal-client read, removed in 0.10.0.
REMOVED = ("OPAL_DEFAULT_DATA_URL",)


def _cli(*args: str, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603  # the tests' own Python, with the test's arguments
        [*_CLI, *args],
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, **env},
        check=False,
    )


def test_run_help_exits_zero_without_a_traceback() -> None:
    result = _cli("run", "--help")

    assert result.returncode == 0, result.stderr
    printed = COLOUR.sub("", result.stdout)
    assert "--engine-type" in printed
    assert "[default: uvicorn]" in printed
    assert "Traceback" not in result.stderr


def test_no_engine_type_starts_uvicorn(monkeypatch: pytest.MonkeyPatch) -> None:
    """uvicorn.run and run_gunicorn are replaced: they would start the client."""
    uvicorn_apps: list[str] = []
    gunicorn_starts: list[tuple[object, ...]] = []
    monkeypatch.setattr(uvicorn, "run", lambda app_path, **_options: uvicorn_apps.append(app_path))
    monkeypatch.setattr(
        corn_utils, "run_gunicorn", lambda *args, **_kwargs: gunicorn_starts.append(args)
    )

    result = CliRunner().invoke(cli.app, ["run"])

    assert result.exit_code == 0, result.output
    assert "-- Starting OPAL client (with uvicorn) --" in result.output
    assert uvicorn_apps == ["opal_client.main:app"]
    assert gunicorn_starts == []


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
    printed: set[str] = set()
    decoder = json.JSONDecoder()
    text = result.stdout[result.stdout.index("{") :]
    while text:
        config, end = decoder.raw_decode(text)
        printed |= set(config)
        text = text[end:].lstrip()
    assert printed, result.stdout
    assert not printed & {*REMOVED, *(n.removeprefix("OPAL_") for n in REMOVED)}
