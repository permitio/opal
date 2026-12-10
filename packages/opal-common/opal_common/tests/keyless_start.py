"""Run an OPAL command in a new interpreter, as a deployment without keys
does: no ``OPAL_AUTH_*`` setting, and the log settings at their defaults."""

import os
import re
import signal
import socket
import subprocess
import sys
from pathlib import Path
from typing import Dict, List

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
        return sock.getsockname()[1]


def keyless_env(**settings: str) -> Dict[str, str]:
    """This process's environment without any ``OPAL_AUTH_*`` setting (the
    tests' own ``OPAL_AUTH_DISABLED`` included) or log module list, plus
    ``settings``."""
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("OPAL_AUTH_")
        and name not in ("OPAL_LOG_MODULE_EXCLUDE_LIST", "OPAL_LOG_MODULE_INCLUDE_LIST")
    }
    env.update(settings)
    return env


def run(argv: List[str], env: Dict[str, str], cwd: Path) -> subprocess.CompletedProcess:
    """``python argv`` in ``cwd``, with its output as text.

    Raises:
        subprocess.TimeoutExpired: the command ran for ``RUN_SECONDS``; it
            is killed with every process it started (an engine's workers).
    """
    command = [sys.executable, *argv]
    with subprocess.Popen(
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


def error_lines(output: str) -> List[str]:
    """The ERROR lines OPAL's log wrote in ``output``, without colour."""
    return [
        line
        for line in COLOUR.sub("", output).splitlines()
        if re.search(r"\|\s*ERROR\s*\|", line)
    ]
