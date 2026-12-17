"""Run an OPAL command in a new interpreter, as a deployment without keys does.

That is, no ``OPAL_AUTH_*`` setting, and the log settings at their defaults.
"""

import contextlib
import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import cast

import pytest

#: The repository's root, where ``scripts/gunicorn_conf.py`` is.
REPO_ROOT = Path(__file__).resolve().parents[4]
#: The escapes that colour text: loguru colours its lines by default
#: (``OPAL_LOG_COLORIZE``), and typer where it forces a terminal.
COLOUR = re.compile(r"\x1b\[[0-9;]*m")
#: Long enough for an interpreter to import the server and stop; a command that
#: does not stop on its own (a server that starts) fails the test instead.
RUN_SECONDS = 30


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        # An AF_INET socket's name is (host, port).
        return cast("int", sock.getsockname()[1])


def keyless_env(**settings: str) -> dict[str, str]:
    """This process's environment without any ``OPAL_AUTH_*`` setting, plus ``settings``.

    The ``OPAL_AUTH_*`` settings left out include the tests' own
    ``OPAL_AUTH_DISABLED``; the log module lists are left out too.
    """
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("OPAL_AUTH_")
        and name not in ("OPAL_LOG_MODULE_EXCLUDE_LIST", "OPAL_LOG_MODULE_INCLUDE_LIST")
    }
    env.update(settings)
    return env


def run(argv: list[str], env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess[str]:
    """``python argv`` in ``cwd``, with its output as text.

    Raises:
        subprocess.TimeoutExpired: the command ran for ``RUN_SECONDS``; it
            is killed with every process it started (an engine's workers).
    """
    command = [sys.executable, *argv]
    with subprocess.Popen(  # noqa: S603  # this interpreter, with the test's arguments
        command,
        env=env,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=RUN_SECONDS)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.communicate()
            raise
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def print_config(
    cwd: Path, package: str, *options: str, **settings: str
) -> subprocess.CompletedProcess[str]:
    """``print-config`` of the package's CLI in ``cwd``, after ``options``.

    It runs with this process's environment plus ``settings``, but without the
    folder of settings files (``OPAL_CONFIG_FILE_DIR``) the CLI would read.

    Skips the test when ``package`` is not installed.
    """
    pytest.importorskip(f"{package}.cli")
    env = {name: value for name, value in os.environ.items() if name != "OPAL_CONFIG_FILE_DIR"}
    env.update(settings)
    command = f"from {package}.cli import cli; cli()"
    return run(["-c", command, *options, "print-config"], env, cwd)


def first_answer(
    argv: list[str], env: dict[str, str], cwd: Path, url: str
) -> tuple[int | None, str]:
    """``python argv`` in ``cwd`` until ``url`` answers.

    Then it is stopped with SIGTERM, as a deployment stops it, with every
    process it started.

    Returns:
        The HTTP status of the first answer, or None when the command ended,
        or ran for ``RUN_SECONDS``, before one; and what it wrote on stderr.
    """
    stderr_path = cwd / "stderr.log"
    with (
        stderr_path.open("w") as stderr,
        subprocess.Popen(  # noqa: S603  # this interpreter, with the test's arguments
            [sys.executable, *argv],
            env=env,
            cwd=cwd,
            stdout=subprocess.DEVNULL,
            stderr=stderr,
            start_new_session=True,
        ) as process,
    ):
        try:
            status = _first_status(process, url)
        finally:
            _stop(process)
    return status, stderr_path.read_text()


def _first_status(process: subprocess.Popen[bytes], url: str) -> int | None:
    deadline = time.monotonic() + RUN_SECONDS
    while process.poll() is None and time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1) as response:  # noqa: S310  # the test's own http URL
                # An http URL opens as an http.client.HTTPResponse.
                return cast("int", response.status)
        except urllib.error.HTTPError as error:
            # The error holds the answer's open body: closing it releases the socket.
            with error:
                return error.code
        except OSError:
            # Not listening yet.
            time.sleep(0.1)
    return None


def _stop(process: subprocess.Popen[bytes]) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    try:
        process.wait(timeout=RUN_SECONDS)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()


def error_lines(output: str) -> list[str]:
    """The ERROR lines OPAL's log wrote in ``output``, without colour."""
    return [
        line for line in COLOUR.sub("", output).splitlines() if re.search(r"\|\s*ERROR\s*\|", line)
    ]
