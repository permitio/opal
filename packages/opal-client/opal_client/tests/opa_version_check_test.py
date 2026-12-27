"""OPA's check for a newer release, and the variable of OPA's own that turns it off.

OPA asks GitHub for its latest release when it starts to serve, and every few hours after. OPA
reads each ``opa run`` option from an ``OPA_RUN_<OPTION>`` variable, and the client starts the
inline OPA with its own environment, so ``OPA_RUN_SKIP_VERSION_CHECK=true`` on the client turns
the check off. ``OPA_RUN_DISABLE_TELEMETRY`` is the option's older name, deprecated in OPA.

The tests point OPA's check at a local stand-in (``OPA_VERSION_CHECK_SERVICE_URL``), so nothing
leaves the machine.
"""

import contextlib
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import override

import pytest
from opal_client.engine.options import OpaServerOptions
from opal_client.engine.runner import OpaRunner
from opal_client.tests.inline_engine_exposure_test import _health_status
from opal_client.tests.opa_argv_real_binary_test import OPA_BINARY
from opal_common.tests.keyless_start import free_port

RELEASES_PATH = "/repos/open-policy-agent/opa/releases/latest"
TURN_OFF_VARIABLES = ("OPA_RUN_SKIP_VERSION_CHECK", "OPA_RUN_DISABLE_TELEMETRY")
STUCK = 30  # only turns a hang into a failure


NEEDS_OPA_ASKING_GITHUB = (
    "needs an opa binary whose version check asks GitHub's releases, as 1.23.3 does "
    "(see opa_argv_real_binary_test.py for where the binary is found)"
)


@pytest.fixture(scope="module")
def opa_asking_github() -> None:
    """Skips the test unless the opa binary checks GitHub's releases, as the one the images ship.

    Older ones asked another service, at another variable. The binary is asked only by the tests
    that need it, so that one that fails or hangs skips them, and not the whole module.
    """
    if OPA_BINARY is None:
        pytest.skip(NEEDS_OPA_ASKING_GITHUB)
    try:
        usage = subprocess.run(
            [OPA_BINARY, "run", "--help"], capture_output=True, text=True, timeout=STUCK, check=True
        )
    except (OSError, subprocess.SubprocessError) as error:
        pytest.skip(f"{NEEDS_OPA_ASKING_GITHUB}; {OPA_BINARY} run --help failed: {error}")
    if "version check against GitHub releases" not in usage.stdout:
        pytest.skip(NEEDS_OPA_ASKING_GITHUB)


def _releases_handler(asked: list[str]) -> type[BaseHTTPRequestHandler]:
    class _Releases(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            asked.append(self.path)
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        @override
        def log_message(self, format: str, *args: object) -> None:
            pass

    return _Releases


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """The paths OPA asks its version check service for, at a local stand-in.

    Neither variable that turns the check off is set.
    """
    for variable in TURN_OFF_VARIABLES:
        monkeypatch.delenv(variable, raising=False)
    paths: list[str] = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _releases_handler(paths))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv(
        "OPA_VERSION_CHECK_SERVICE_URL", f"http://127.0.0.1:{server.server_address[1]}"
    )
    try:
        yield paths
    finally:
        server.shutdown()
        server.server_close()


def _asked_by_the_time_opa_stops(asked: list[str]) -> list[str]:
    """Runs the inline OPA until it serves, stops it, and gives what it asked for before it exited.

    OPA runs with the argv and the environment the client builds, on a free port of 127.0.0.1,
    and is stopped as the client stops it (SIGTERM). With its check on, OPA does not exit before
    its first check has had its answer, so a check it made is in ``asked`` once it has exited.
    """
    port = free_port()
    runner = OpaRunner(options=OpaServerOptions())
    arguments = [
        f"--addr=127.0.0.1:{port}" if arg.startswith("--addr") else arg
        for arg in runner.get_arguments()
    ]
    assert OPA_BINARY is not None, "run only by tests that use opa_asking_github"
    with tempfile.TemporaryFile(mode="w+") as output:
        process = subprocess.Popen(
            [OPA_BINARY, *arguments],
            stdout=output,
            stderr=subprocess.STDOUT,
            env=runner.get_environment(),
        )
        try:
            deadline = time.monotonic() + STUCK
            while True:
                if process.poll() is not None:
                    output.seek(0)
                    pytest.fail(f"opa {arguments} exited: {output.read()}")
                with contextlib.suppress(OSError):
                    if _health_status("127.0.0.1", port, timeout=1) == 200:
                        break
                assert time.monotonic() < deadline, f"opa did not answer on 127.0.0.1:{port}"
                time.sleep(0.1)
            process.terminate()
            process.wait(timeout=STUCK)
            assert process.returncode >= 0, "the signal killed OPA instead of OPA stopping"
        finally:
            process.kill()
            process.wait()
    return list(asked)


@pytest.mark.parametrize("variable", TURN_OFF_VARIABLES)
def test_the_variable_that_turns_the_check_off_reaches_opa(
    monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    monkeypatch.setenv(variable, "true")

    assert OpaRunner().get_environment()[variable] == "true"


@pytest.mark.usefixtures("opa_asking_github")
def test_the_inline_opa_asks_for_its_latest_release(asked: list[str]) -> None:
    requests = _asked_by_the_time_opa_stops(asked)

    assert requests[:1] == [RELEASES_PATH]


@pytest.mark.usefixtures("opa_asking_github")
@pytest.mark.parametrize("variable", TURN_OFF_VARIABLES)
def test_the_inline_opa_does_not_ask_with_the_variable_set(
    monkeypatch: pytest.MonkeyPatch, asked: list[str], variable: str
) -> None:
    monkeypatch.setenv(variable, "true")

    requests = _asked_by_the_time_opa_stops(asked)

    assert requests == []
