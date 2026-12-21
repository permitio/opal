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
from pathlib import Path

import pytest
import uvicorn
from opal_client import cli
from opal_common import corn_utils
from opal_common.tests.keyless_start import keyless_env, run
from typer.testing import CliRunner

#: The escapes that colour text: typer colours its help where it forces a
#: terminal, as with GITHUB_ACTIONS, FORCE_COLOR or PY_COLORS set.
COLOUR = re.compile(r"\x1b\[[0-9;]*m")
_CLI = [sys.executable, "-c", "from opal_client.cli import cli; cli()"]
#: Settings nothing in opal-client read, removed in 0.10.0.
REMOVED = ("OPAL_DEFAULT_DATA_URL",)


def _cli(*args: str, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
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


def test_gunicorn_workers_import_the_client_themselves(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mutation: a client made in the command would be one that its workers share."""
    started: list[tuple[object, ...]] = []
    monkeypatch.setattr(corn_utils, "run_gunicorn", lambda *args, **_kwargs: started.append(args))

    result = CliRunner().invoke(cli.app, ["run", "--engine-type", "gunicorn"])

    assert result.exit_code == 0, result.output
    assert [app for app, *_options in started] == ["opal_client.main:app"]


def test_an_unknown_engine_type_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mutation: any name but gunicorn's, such as a misspelled one, started uvicorn."""
    started: list[tuple[object, ...]] = []
    for engine in ("run_uvicorn", "run_gunicorn"):
        monkeypatch.setattr(corn_utils, engine, lambda *args, **_kwargs: started.append(args))

    result = CliRunner().invoke(cli.app, ["run", "--engine-type", "gunicron"])

    assert result.exit_code == 2, result.output
    assert "gunicron" in result.stderr
    assert started == []


_PRINT_TOKEN = """
import os
from opal_client import cli
from opal_common import corn_utils

corn_utils.run_uvicorn = lambda *_args, **_kwargs: print(os.environ.get("OPAL_CLIENT_TOKEN"))
cli.cli()
"""


@pytest.mark.parametrize(("count", "token"), [("1", "None"), ("2", "client-token-option")])
def test_the_options_are_in_the_environment_only_for_workers_that_read_them_there(
    tmp_path: Path, count: str, token: str
) -> None:
    """Uvicorn runs one worker in the command's process, which has the options."""
    options = ["--client-token", "client-token-option", "--client-api-server-worker-count", count]
    env = keyless_env(OPAL_AUTH_DISABLED="true")

    result = run(["-c", _PRINT_TOKEN, *options, "run"], env, tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[-1] == token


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
