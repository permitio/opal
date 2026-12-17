"""A server or client that cannot bind its port logs why before it exits.

This holds with the default log module lists.

uvicorn logs the bind error from ``uvicorn.server`` and exits with code 3,
the code a refused setting also exits with. ``configure_logs`` hands the
record to loguru under that module's name; with ``uvicorn.server`` filtered
out, a single-worker ``opal-server run`` on a port in use showed the
application start and stop, then exited 3 without a word about the port.
"""

import socket
import textwrap
from typing import TYPE_CHECKING

from opal_common.tests.keyless_start import COLOUR, error_lines, keyless_env, run

if TYPE_CHECKING:
    from pathlib import Path

#: A port held by another socket, served as OPAL's app is served by one
#: uvicorn worker: a ``Config`` without a log config of its own, and
#: ``configure_logs`` called as building an OpalServer or OpalClient calls it.
PORT_IN_USE = textwrap.dedent(
    """
    import sys

    import uvicorn
    from fastapi import FastAPI
    from opal_common.logger import configure_logs

    port = int(sys.argv[1])
    config = uvicorn.Config(FastAPI(), host="127.0.0.1", port=port, log_config=None)
    configure_logs()
    uvicorn.Server(config).run()
    """
)


def test_a_port_in_use_is_logged_before_the_exit(tmp_path: Path) -> None:
    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))
        held.listen()
        port = str(held.getsockname()[1])

        result = run(["-c", PORT_IN_USE, port], keyless_env(), tmp_path)

    output = COLOUR.sub("", result.stdout + result.stderr)
    assert result.returncode == 3, output
    assert any(
        "uvicorn.server" in line and "address already in use" in line.lower()
        for line in error_lines(output)
    ), output
