"""The gunicorn worker class the server and the client run under.

The one ``run_gunicorn`` configures, and the one the images' ``scripts/start.sh``
passes with ``-k``.

Each is loaded in a fresh interpreter that turns DeprecationWarning into an
error, since a module imported once in the test process does not warn again.
"""

import re
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, cast

import gunicorn.app.base
from opal_common import corn_utils

if TYPE_CHECKING:
    import pytest

START_SH = Path(__file__).resolve().parents[4] / "scripts" / "start.sh"

_LOAD = (
    "import importlib, sys\n"
    "from gunicorn.workers.base import Worker\n"
    "module, _, name = sys.argv[1].rpartition('.')\n"
    "worker = getattr(importlib.import_module(module), name)\n"
    "assert issubclass(worker, Worker), worker\n"
)


def _loads_cleanly(worker_class: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603  # this interpreter, loading a worker class the test names
        [sys.executable, "-W", "error::DeprecationWarning", "-c", _LOAD, worker_class],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _run_gunicorn_worker_class(monkeypatch: pytest.MonkeyPatch) -> str:
    started: list[gunicorn.app.base.BaseApplication] = []

    def _record(app: gunicorn.app.base.BaseApplication) -> None:
        started.append(app)

    monkeypatch.setattr(gunicorn.app.base.BaseApplication, "run", _record)
    corn_utils.run_gunicorn(app=object(), number_of_workers=1)
    (app,) = started
    config = app.cfg
    assert config is not None, "run_gunicorn ran the app before loading its configuration"
    # gunicorn has no type annotations.
    return cast("str", config.worker_class_str)


def _start_sh_worker_class() -> str:
    # A pattern with one group finds the group's strings.
    (worker_class,) = cast("list[str]", re.findall(r"\s-k\s+(\S+)", START_SH.read_text()))
    return worker_class


def test_run_gunicorn_runs_a_worker_class_that_loads_without_deprecation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _loads_cleanly(_run_gunicorn_worker_class(monkeypatch))

    assert result.returncode == 0, result.stderr


def test_the_images_start_script_runs_a_worker_class_that_loads_without_deprecation() -> None:
    result = _loads_cleanly(_start_sh_worker_class())

    assert result.returncode == 0, result.stderr
