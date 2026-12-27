"""The images start gunicorn with ``scripts/start.sh``.

gunicorn must be the container's main process, so that a stop's SIGTERM
reaches it, and it gives its workers GUNICORN_GRACEFUL_TIMEOUT seconds (20
by default) to finish before it kills them: under Kubernetes' default
30-second grace period, so gunicorn ends its workers itself and exits before
the container is killed.

``start.sh`` runs here with a stand-in for gunicorn that records its
arguments, which gunicorn's own option parser then reads, and its HOME, and
waits for a SIGTERM.

With ``OPAL_ENABLE_DATADOG_APM`` on, ``start.sh`` runs gunicorn under
``ddtrace-run``. It reads the variable as OPAL reads a boolean setting, so
the image traces exactly when opal-server's own APM setting is on, and it
refuses to start on a value OPAL refuses. A stand-in for ``ddtrace-run``
records that it ran and starts its command.

Several workers need a broadcast URI, or they would not share their updates.
A blank one is none, as in opal-server.
"""

import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Iterable
from pathlib import Path
from typing import cast

import pytest
from decouple import UndefinedValueError
from gunicorn.config import Config
from opal_common.confi.confi import (
    FALSE_STRINGS,
    TRUE_STRINGS,
    NotABooleanError,
    UnreadableSettingError,
    cast_boolean,
)

START_SH = Path(__file__).resolve().parents[4] / "scripts" / "start.sh"
WAIT = 30  # seconds
APM = "OPAL_ENABLE_DATADOG_APM"

_FAKE_GUNICORN = """#!{python}
import json, os, signal, sys, time
from pathlib import Path

folder = Path({folder!r})

def on_sigterm(signum, frame):
    (folder / "sigterm").write_text("")
    sys.exit(0)

signal.signal(signal.SIGTERM, on_sigterm)
(folder / "args.json").write_text(json.dumps(sys.argv[1:]))
(folder / "home.json").write_text(json.dumps(os.environ.get("HOME")))
if {wait!r}:
    time.sleep({seconds!r})
"""

_FAKE_DDTRACE_RUN = """#!{python}
import os, sys
from pathlib import Path

(Path({folder!r}) / "ddtrace-run").write_text("")
os.execvp(sys.argv[1], sys.argv[1:])
"""

BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(BASH is None, reason="needs bash")


def _executable(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _start(
    tmp_path: Path, *, wait: bool, unset: Iterable[str] = (), **env: str
) -> subprocess.Popen[str]:
    """Runs start.sh with the stand-ins for gunicorn and ddtrace-run on PATH.

    The variables ``unset`` names are left out of its environment.
    """
    assert BASH is not None, "pytestmark skips the tests without bash"
    fake = tmp_path / "bin" / "gunicorn"
    fake.parent.mkdir()
    _executable(
        fake,
        _FAKE_GUNICORN.format(python=sys.executable, folder=str(tmp_path), wait=wait, seconds=WAIT),
    )
    _executable(
        fake.parent / "ddtrace-run",
        _FAKE_DDTRACE_RUN.format(python=sys.executable, folder=str(tmp_path)),
    )
    base: dict[str, str] = {k: v for k, v in os.environ.items() if not k.startswith("GUNICORN_")}
    base.pop("OPAL_ENABLE_DATADOG_APM", None)
    for name in unset:
        base.pop(name, None)
    return subprocess.Popen(
        [BASH, str(START_SH)],
        env={
            **base,
            "PATH": f"{fake.parent}{os.pathsep}{base.get('PATH', '')}",
            "UVICORN_NUM_WORKERS": "1",
            "UVICORN_PORT": "7002",
            "UVICORN_ASGI_APP": "opal_server.main:app",
            **env,
        },
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _wait_for(path: Path) -> None:
    deadline = time.monotonic() + WAIT
    while not path.exists():
        assert time.monotonic() < deadline, f"{path.name} never appeared"
        time.sleep(0.02)


def _gunicorn_config(tmp_path: Path, **env: str) -> Config:
    """The gunicorn config start.sh starts gunicorn with."""
    process = _start(tmp_path, wait=False, **env)
    _stdout, stderr = process.communicate(timeout=60)
    assert process.returncode == 0, stderr
    cfg = Config()
    args = json.loads((tmp_path / "args.json").read_text())
    parsed = cfg.parser().parse_args(args)
    for name, value in vars(parsed).items():
        if name in cfg.settings and value is not None:
            cfg.set(name, value)
    return cfg


def _home(tmp_path: Path, unset: Iterable[str] = (), **env: str) -> str | None:
    """The HOME start.sh starts gunicorn with, None when it is unset."""
    process = _start(tmp_path, wait=False, unset=unset, **env)
    _stdout, stderr = process.communicate(timeout=60)
    assert process.returncode == 0, stderr
    # The stand-in writes json.dumps(os.environ.get("HOME")).
    return cast(str | None, json.loads((tmp_path / "home.json").read_text()))


def test_a_sigterm_to_the_started_process_reaches_gunicorn(tmp_path: Path) -> None:
    """A container's stop signals its main process, which is the one start.sh runs as.

    gunicorn replaces the shell, so it gets the signal.
    """
    with _start(tmp_path, wait=True) as process:
        try:
            _wait_for(tmp_path / "args.json")
            process.send_signal(signal.SIGTERM)
            process.wait(timeout=WAIT)
            _wait_for(tmp_path / "sigterm")
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


def test_graceful_timeout_defaults_to_twenty_seconds(tmp_path: Path) -> None:
    cfg = _gunicorn_config(tmp_path)

    assert cfg.graceful_timeout == 20


def test_graceful_timeout_follows_its_variable(tmp_path: Path) -> None:
    cfg = _gunicorn_config(tmp_path, GUNICORN_GRACEFUL_TIMEOUT="7")

    assert cfg.graceful_timeout == 7


def test_the_other_gunicorn_settings_are_kept(tmp_path: Path) -> None:
    cfg = _gunicorn_config(tmp_path, GUNICORN_TIMEOUT="45", GUNICORN_KEEP_ALIVE_TIMEOUT="9")

    assert cfg.bind == ["0.0.0.0:7002"]
    assert cfg.workers == 1
    assert cfg.timeout == 45
    assert cfg.keepalive == 9
    assert cfg.worker_class_str == "uvicorn_worker.UvicornWorker"


@pytest.mark.parametrize("uri", ["", "  "], ids=["empty", "spaces"])
def test_several_workers_do_not_start_with_a_blank_broadcast_uri(tmp_path: Path, uri: str) -> None:
    process = _start(tmp_path, wait=False, OPAL_BROADCAST_URI=uri, UVICORN_NUM_WORKERS="2")
    stdout, stderr = process.communicate(timeout=60)

    assert process.returncode == 1, stderr
    assert "OPAL_BROADCAST_URI must be set when having multiple workers" in stdout
    assert not (tmp_path / "args.json").exists()


@pytest.mark.parametrize(
    ("uri", "workers"),
    [("", "1"), ("  ", "1"), ("postgres://db/opal", "2")],
    ids=["empty", "spaces", "set"],
)
def test_one_worker_or_a_broadcast_uri_starts(tmp_path: Path, uri: str, workers: str) -> None:
    cfg = _gunicorn_config(tmp_path, OPAL_BROADCAST_URI=uri, UVICORN_NUM_WORKERS=workers)

    assert cfg.workers == int(workers)


def _opal_reads(value: str) -> bool:
    """What OPAL's settings make of the variable.

    An empty value is unset, which leaves APM at its default, off.
    """
    try:
        return cast_boolean(value)
    except UndefinedValueError:
        return False


_SPELLINGS = (*TRUE_STRINGS, *FALSE_STRINGS)
_READABLE = tuple(
    dict.fromkeys(
        (
            *_SPELLINGS,
            *(spelling.upper() for spelling in _SPELLINGS),
            *(spelling.capitalize() for spelling in _SPELLINGS),
            " true ",
            "\tYes\n",
            " off",
            "",
            "   ",
        )
    )
)
_UNREADABLE = ("bogus", "2", "-1", "enabled", "truthy", "nope", "y e s", "on off")


@pytest.mark.parametrize("value", _READABLE, ids=repr)
def test_ddtrace_run_follows_the_setting_as_opal_reads_it(tmp_path: Path, value: str) -> None:
    process = _start(tmp_path, wait=False, **{APM: value})
    _stdout, stderr = process.communicate(timeout=60)

    assert process.returncode == 0, stderr
    assert (tmp_path / "args.json").exists()
    assert (tmp_path / "ddtrace-run").exists() == _opal_reads(value)


def test_without_the_setting_gunicorn_runs_without_ddtrace_run(tmp_path: Path) -> None:
    process = _start(tmp_path, wait=False)
    _stdout, stderr = process.communicate(timeout=60)

    assert process.returncode == 0, stderr
    assert (tmp_path / "args.json").exists()
    assert not (tmp_path / "ddtrace-run").exists()


@pytest.mark.parametrize("value", _UNREADABLE, ids=repr)
def test_a_value_opal_cannot_read_stops_the_start(tmp_path: Path, value: str) -> None:
    with pytest.raises(NotABooleanError):
        cast_boolean(value)
    refusal = str(UnreadableSettingError(APM, NotABooleanError(value), sensitive=False))

    process = _start(tmp_path, wait=False, **{APM: value})
    _stdout, stderr = process.communicate(timeout=60)

    assert process.returncode == 1
    assert refusal in stderr.splitlines()
    assert not (tmp_path / "args.json").exists()
    assert not (tmp_path / "ddtrace-run").exists()


_ROOT_HAS_OPAL_PATHS = Path("/.local").exists() or Path("/.ssh").exists()


@pytest.mark.parametrize(
    ("unset", "env"),
    [
        pytest.param((), {"HOME": "/"}, id="HOME is /"),
        pytest.param((), {"HOME": ""}, id="HOME is empty"),
        pytest.param(("HOME",), {}, id="HOME is unset"),
    ],
)
def test_a_uid_with_no_home_gets_the_image_user_s(
    tmp_path: Path, unset: tuple[str, ...], env: dict[str, str]
) -> None:
    """A uid with no passwd entry, as OpenShift runs the images, has HOME / (or none).

    There OPAL could not keep OPAL_BASE_DIR or the SSH key.
    """
    if env.get("HOME") == "/" and _ROOT_HAS_OPAL_PATHS:
        pytest.skip("this machine has /.local or /.ssh, which keep HOME=/")

    assert _home(tmp_path, unset=unset, **env) == "/opal"


@pytest.mark.parametrize("home", ["/root", "/opal", "/home/someone"])
def test_a_uid_with_a_home_keeps_it(tmp_path: Path, home: str) -> None:
    """Root and the image's own user keep their HOME.

    With it they keep the default OPAL_BASE_DIR and SSH key file they had.
    """
    assert _home(tmp_path, HOME=home) == home
