"""The images start gunicorn with ``scripts/start.sh``.

gunicorn must be the container's main process, so that a stop's SIGTERM
reaches it, and it gives its workers GUNICORN_GRACEFUL_TIMEOUT seconds (20
by default) to finish before it kills them: under Kubernetes' default
30-second grace period, so gunicorn ends its workers itself and exits before
the container is killed.

``start.sh`` runs here with a stand-in for gunicorn that records its
arguments, which gunicorn's own option parser then reads, and its HOME, and
waits for a SIGTERM.
"""

import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, Iterable, Optional

import pytest
from gunicorn.config import Config

START_SH = Path(__file__).resolve().parents[4] / "scripts" / "start.sh"
WAIT = 10  # seconds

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

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _start(
    tmp_path: Path, wait: bool, unset: Iterable[str] = (), **env: str
) -> subprocess.Popen:
    """Runs start.sh with the stand-in for gunicorn on PATH, and without the
    variables ``unset`` names."""
    fake = tmp_path / "bin" / "gunicorn"
    fake.parent.mkdir()
    fake.write_text(
        _FAKE_GUNICORN.format(
            python=sys.executable, folder=str(tmp_path), wait=wait, seconds=WAIT
        )
    )
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    base: Dict[str, str] = {
        k: v for k, v in os.environ.items() if not k.startswith("GUNICORN_")
    }
    base.pop("OPAL_ENABLE_DATADOG_APM", None)
    for name in unset:
        base.pop(name, None)
    return subprocess.Popen(
        ["bash", str(START_SH)],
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


def _wait_for(path: Path):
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


def _home(tmp_path: Path, unset: Iterable[str] = (), **env: str) -> Optional[str]:
    """The HOME start.sh starts gunicorn with, None when it is unset."""
    process = _start(tmp_path, wait=False, unset=unset, **env)
    _stdout, stderr = process.communicate(timeout=60)
    assert process.returncode == 0, stderr
    return json.loads((tmp_path / "home.json").read_text())


def test_a_sigterm_to_the_started_process_reaches_gunicorn(tmp_path):
    """A container's stop signals its main process, which is the one start.sh
    runs as: gunicorn replaces the shell, so it gets the signal."""
    process = _start(tmp_path, wait=True)
    try:
        _wait_for(tmp_path / "args.json")
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=WAIT)
        _wait_for(tmp_path / "sigterm")
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


def test_graceful_timeout_defaults_to_twenty_seconds(tmp_path):
    cfg = _gunicorn_config(tmp_path)

    assert cfg.graceful_timeout == 20


def test_graceful_timeout_follows_its_variable(tmp_path):
    cfg = _gunicorn_config(tmp_path, GUNICORN_GRACEFUL_TIMEOUT="7")

    assert cfg.graceful_timeout == 7


def test_the_other_gunicorn_settings_are_kept(tmp_path):
    cfg = _gunicorn_config(
        tmp_path, GUNICORN_TIMEOUT="45", GUNICORN_KEEP_ALIVE_TIMEOUT="9"
    )

    assert cfg.bind == ["0.0.0.0:7002"]
    assert cfg.workers == 1
    assert cfg.timeout == 45
    assert cfg.keepalive == 9
    assert cfg.worker_class_str == "uvicorn_worker.UvicornWorker"


_ROOT_HAS_OPAL_PATHS = Path("/.local").exists() or Path("/.ssh").exists()


@pytest.mark.parametrize(
    "unset, env",
    [
        pytest.param((), {"HOME": "/"}, id="HOME is /"),
        pytest.param((), {"HOME": ""}, id="HOME is empty"),
        pytest.param(("HOME",), {}, id="HOME is unset"),
    ],
)
def test_a_uid_with_no_home_gets_the_image_user_s(tmp_path, unset, env):
    """A uid with no passwd entry, as OpenShift runs the images, has HOME /
    (or none), where OPAL could not keep OPAL_BASE_DIR or the SSH key."""
    if env.get("HOME") == "/" and _ROOT_HAS_OPAL_PATHS:
        pytest.skip("this machine has /.local or /.ssh, which keep HOME=/")

    assert _home(tmp_path, unset=unset, **env) == "/opal"


@pytest.mark.parametrize("home", ["/root", "/opal", "/home/someone"])
def test_a_uid_with_a_home_keeps_it(tmp_path, home):
    """Root and the image's own user keep their HOME, and with it the default
    OPAL_BASE_DIR and SSH key file they had."""
    assert _home(tmp_path, HOME=home) == home
