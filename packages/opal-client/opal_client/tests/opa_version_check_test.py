"""OPA's check for a newer release, and the variable of OPA's own that turns it off.

OPA asks GitHub for its latest release when it starts to serve, and every few hours after. OPA
reads each ``opa run`` option from an ``OPA_RUN_<OPTION>`` variable, and the client starts the
inline OPA with its own environment, so ``OPA_RUN_SKIP_VERSION_CHECK=true`` on the client turns
the check off. ``OPA_RUN_DISABLE_TELEMETRY`` is the option's older name, deprecated in OPA.

The tests point OPA's check at a local stand-in (``OPA_VERSION_CHECK_SERVICE_URL``), so nothing
leaves the machine.
"""

import subprocess
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import override

import pytest
from opal_client.engine.options import OpaServerOptions
from opal_client.engine.runner import OpaRunner
from opal_client.tests.inline_engine_exposure_test import _real_opa
from opal_client.tests.opa_argv_real_binary_test import OPA_BINARY
from opal_common.tests.keyless_start import free_port

RELEASES_PATH = "/repos/open-policy-agent/opa/releases/latest"
TURN_OFF_VARIABLES = ("OPA_RUN_SKIP_VERSION_CHECK", "OPA_RUN_DISABLE_TELEMETRY")
# OPA asks as soon as it serves, within milliseconds of its first healthy answer.
SECONDS_TO_ASK = 3.0


def _opa_asks_github() -> bool:
    """Whether the opa binary checks GitHub's releases, as the one the images ship does.

    Older ones asked another service, at another variable.
    """
    if OPA_BINARY is None:
        return False
    usage = subprocess.run(
        [OPA_BINARY, "run", "--help"], capture_output=True, text=True, timeout=10, check=True
    )
    return "version check against GitHub releases" in usage.stdout


requires_opa_asking_github = pytest.mark.skipif(
    not _opa_asks_github(),
    reason="needs an opa binary whose version check asks GitHub's releases, as 1.23.3 does "
    "(see opa_argv_real_binary_test.py for where the binary is found)",
)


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


def _wait_for_a_request(asked: list[str]) -> list[str]:
    deadline = time.monotonic() + SECONDS_TO_ASK
    while not asked and time.monotonic() < deadline:
        time.sleep(0.05)
    return list(asked)


@pytest.mark.parametrize("variable", TURN_OFF_VARIABLES)
def test_the_variable_that_turns_the_check_off_reaches_opa(
    monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    monkeypatch.setenv(variable, "true")

    assert OpaRunner().get_environment()[variable] == "true"


@requires_opa_asking_github
def test_the_inline_opa_asks_for_its_latest_release(asked: list[str]) -> None:
    with _real_opa(OpaServerOptions(), free_port()):
        requests = _wait_for_a_request(asked)

    assert requests[:1] == [RELEASES_PATH]


@requires_opa_asking_github
@pytest.mark.parametrize("variable", TURN_OFF_VARIABLES)
def test_the_inline_opa_does_not_ask_with_the_variable_set(
    monkeypatch: pytest.MonkeyPatch, asked: list[str], variable: str
) -> None:
    monkeypatch.setenv(variable, "true")

    with _real_opa(OpaServerOptions(), free_port()):
        requests = _wait_for_a_request(asked)

    assert requests == []
