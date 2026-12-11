"""The CLI reads the master token and the client token from an environment
variable, an option or a hidden prompt; the positional form still works for
now, with a deprecation warning on stderr."""

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, Iterator, List

import pytest
from opal_common.cli.typer_app import get_typer_app
from typer.testing import CliRunner

MASTER_TOKEN = "FAKE-MASTER-TOKEN-123"
CLIENT_TOKEN = "FAKE-CLIENT-TOKEN-456"
ISSUED_TOKEN = "FAKE-ISSUED-JWT-789"
UPDATE_ARGS = ["--src-url", "https://data.example.com/users", "-t", "users"]
#: The escapes that colour text: typer colours its help where it forces a
#: terminal, as with GITHUB_ACTIONS, FORCE_COLOR or PY_COLORS set.
COLOUR = re.compile(r"\x1b\[[0-9;]*m")


class _Server:
    def __init__(self):
        #: The Authorization header of each request, None when absent.
        self.authorizations: List[str] = []
        self.url = ""


@pytest.fixture
def server(monkeypatch) -> Iterator[_Server]:
    """A local OPAL server stand-in that records each request's Authorization
    header and answers as POST /token and POST /data/config do."""
    recorded = _Server()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            recorded.authorizations.append(self.headers.get("Authorization"))
            body = (
                {"token": ISSUED_TOKEN} if self.path == "/token" else {"status": "ok"}
            )
            payload = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    recorded.url = f"http://127.0.0.1:{httpd.server_address[1]}"
    # The CLI's aiohttp sessions honour proxy settings (trust_env).
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    try:
        yield recorded
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join()


def _invoke(args: List[str], env: Dict[str, str] = None, input: str = None):
    # Wide enough that the help's columns do not cut the env var names short.
    unset = {"OPAL_MASTER_TOKEN": None, "OPAL_CLIENT_TOKEN": None, "COLUMNS": "200"}
    return CliRunner().invoke(
        get_typer_app(), args, env={**unset, **(env or {})}, input=input
    )


def _help(command: str) -> str:
    """``command --help`` as plain text."""
    result = _invoke([command, "--help"])
    assert result.exit_code == 0, result.output
    return COLOUR.sub("", result.stdout)


# --- obtain-token -------------------------------------------------------------


def _obtain(server: _Server, *args: str, **kwargs):
    return _invoke(["obtain-token", "--server-url", server.url, *args], **kwargs)


def test_obtain_token_reads_the_master_token_from_the_environment(server):
    result = _obtain(server, env={"OPAL_MASTER_TOKEN": MASTER_TOKEN})

    assert result.exit_code == 0, result.output
    assert result.stdout == f"{ISSUED_TOKEN}\n"
    assert result.stderr == ""
    assert server.authorizations == [f"bearer {MASTER_TOKEN}"]


def test_obtain_token_takes_the_master_token_as_an_option(server):
    result = _obtain(server, "--master-token", MASTER_TOKEN)

    assert result.exit_code == 0, result.output
    assert result.stdout == f"{ISSUED_TOKEN}\n"
    assert result.stderr == ""
    assert server.authorizations == [f"bearer {MASTER_TOKEN}"]


def test_obtain_token_prompts_for_the_master_token_without_echoing_it(server):
    result = _obtain(server, input=f"{MASTER_TOKEN}\n")

    assert result.exit_code == 0, result.output
    assert MASTER_TOKEN not in result.output
    # The test runner stands in for the terminal's hidden input by writing a
    # newline to stdout; a real terminal gets it, not stdout.
    assert result.stdout.strip() == ISSUED_TOKEN
    assert result.stderr.startswith("Master token:")
    assert server.authorizations == [f"bearer {MASTER_TOKEN}"]


def test_obtain_token_without_a_master_token_or_a_terminal_aborts(server):
    result = _obtain(server, input="")

    assert result.exit_code == 1
    assert server.authorizations == []


@pytest.mark.parametrize(
    "env",
    [{}, {"OPAL_MASTER_TOKEN": "FAKE-OTHER-TOKEN-000"}],
    ids=["alone", "over-the-environment"],
)
def test_obtain_token_still_takes_a_positional_master_token_with_a_warning(server, env):
    result = _obtain(server, MASTER_TOKEN, env=env)

    assert result.exit_code == 0, result.output
    assert result.stdout == f"{ISSUED_TOKEN}\n"
    assert "deprecated" in result.stderr
    assert "OPAL_MASTER_TOKEN" in result.stderr
    assert MASTER_TOKEN not in result.stderr
    assert server.authorizations == [f"bearer {MASTER_TOKEN}"]


def test_obtain_token_help_documents_the_option_not_the_positional():
    help_text = _help("obtain-token")

    assert "[OPTIONS] [MASTER_TOKEN (deprecated)]" in help_text
    assert "--master-token" in help_text
    assert "[env var: OPAL_MASTER_TOKEN]" in help_text
    assert "Arguments" not in help_text


# --- publish-data-update -----------------------------------------------------


def _publish(server: _Server, *args: str, **kwargs):
    return _invoke(
        ["publish-data-update", "--server-url", server.url, *UPDATE_ARGS, *args],
        **kwargs,
    )


def test_publish_reads_the_client_token_from_the_environment(server):
    result = _publish(server, env={"OPAL_CLIENT_TOKEN": CLIENT_TOKEN})

    assert result.exit_code == 0, result.output
    assert "Event Published Successfully" in result.stdout
    assert result.stderr == ""
    assert server.authorizations == [f"bearer {CLIENT_TOKEN}"]


def test_publish_takes_the_client_token_as_an_option(server):
    result = _publish(server, "--token", CLIENT_TOKEN)

    assert result.exit_code == 0, result.output
    assert result.stderr == ""
    assert server.authorizations == [f"bearer {CLIENT_TOKEN}"]


def test_publish_without_a_client_token_sends_no_authorization(server):
    result = _publish(server)

    assert result.exit_code == 0, result.output
    assert "Event Published Successfully" in result.stdout
    assert server.authorizations == [None]


def test_publish_still_takes_a_positional_client_token_with_a_warning(server):
    result = _invoke(
        ["publish-data-update", CLIENT_TOKEN, "--server-url", server.url, *UPDATE_ARGS]
    )

    assert result.exit_code == 0, result.output
    assert "deprecated" in result.stderr
    assert "OPAL_CLIENT_TOKEN" in result.stderr
    assert CLIENT_TOKEN not in result.stderr
    assert server.authorizations == [f"bearer {CLIENT_TOKEN}"]


def test_publish_help_documents_the_option_not_the_positional():
    help_text = _help("publish-data-update")

    assert "[OPTIONS] [TOKEN (deprecated)]" in help_text
    assert "--token" in help_text
    assert "[env var: OPAL_CLIENT_TOKEN]" in help_text
    assert "Arguments" not in help_text
