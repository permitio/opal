"""The gunicorn worker class the server and the client run under, and how its workers start.

The one ``run_gunicorn`` configures, and the one the images' ``scripts/start.sh``
passes with ``-k``.

Each is loaded in a fresh interpreter that turns DeprecationWarning into an
error, since a module imported once in the test process does not warn again.
"""

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import cast

import gunicorn.app.base
import pytest
from opal_common import corn_utils
from opal_common.tests.keyless_start import free_port, run

START_SH = Path(__file__).resolve().parents[4] / "scripts" / "start.sh"

_LOAD = (
    "import importlib, sys\n"
    "from gunicorn.workers.base import Worker\n"
    "module, _, name = sys.argv[1].rpartition('.')\n"
    "worker = getattr(importlib.import_module(module), name)\n"
    "assert issubclass(worker, Worker), worker\n"
)


def _loads_cleanly(worker_class: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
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
    corn_utils.run_gunicorn("app:app", number_of_workers=1)
    (app,) = started
    config = app.cfg
    assert config is not None, "run_gunicorn ran the app before loading its configuration"
    # gunicorn has no type annotations.
    return cast(str, config.worker_class_str)


def _start_sh_worker_class() -> str:
    # A pattern with one group finds the group's strings.
    (worker_class,) = cast(list[str], re.findall(r"\s-k\s+(\S+)", START_SH.read_text()))
    return worker_class


def test_run_gunicorn_runs_a_worker_class_that_loads_without_deprecation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _loads_cleanly(_run_gunicorn_worker_class(monkeypatch))

    assert result.returncode == 0, result.stderr


def test_the_images_start_script_runs_a_worker_class_that_loads_without_deprecation() -> None:
    result = _loads_cleanly(_start_sh_worker_class())

    assert result.returncode == 0, result.stderr


_REFUSING_APP = """
import os
import signal
import sys
import time
from pathlib import Path

# The end of one worker has the other stopped: without this, it might not end by itself.
signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path(f"worker-{os.getpid()}").touch()
while len(list(Path().glob("worker-*"))) < 2:
    time.sleep(0.01)
sys.exit(3)
"""


def test_gunicorn_ends_with_the_exit_code_of_workers_that_refuse_together(tmp_path: Path) -> None:
    """Each of two workers imports the app, which waits for the other and then refuses to start.

    Mutation: the second refusal, which gunicorn meets while it stops for the first, ended the
    process with a traceback and exit code 1.
    """
    (tmp_path / "refusing.py").write_text(_REFUSING_APP)
    start = "from opal_common.corn_utils import run_gunicorn; "
    call = f"run_gunicorn('refusing:app', 2, port={free_port()})"

    result = run(["-c", start + call], dict(os.environ), tmp_path)

    assert len(list(tmp_path.glob("worker-*"))) == 2, result.stderr
    assert result.returncode == 3, result.stderr
    assert "Traceback" not in result.stderr
