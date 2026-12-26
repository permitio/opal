"""The CLI reads the master token and the client token from a variable, an option or a prompt.

That is an environment variable, an option or a hidden prompt; the positional
form still works for now, with a deprecation warning on stderr. obtain-token
reports a refused
request, a reply with no token, an unreachable server and options it cannot
use, a --server-url with credentials among them, on stderr and exits with 1,
with no traceback; publish-data-update does the same for a refused update, a
server it cannot reach and input it cannot publish, and publishes a single
entry given without --topic on policy_data. A request with a token carries it
whatever ``~/.netrc`` holds for the server's host; one without a token carries
the netrc file's credentials, and takes the proxy that the environment gives each
URL it is redirected to, as before.
"""

import json
import re
import socket
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, override

import pytest
from aiohttp import encode_basic_auth
from opal_common.cli.typer_app import get_typer_app
from opal_common.tests.http_env_fixtures import (
    NETRC_ENTRIES,
    NETRC_PASSWORD,
    NETRC_USER,
    PROXY_AUTHORIZATION,
    ProxiedRequest,
    clear_proxy_env,
    redirecting_proxy,
    write_netrc,
)
from typer.testing import CliRunner, Result

MASTER_TOKEN = "FAKE-MASTER-TOKEN-123"
CLIENT_TOKEN = "FAKE-CLIENT-TOKEN-456"
ISSUED_TOKEN = "FAKE-ISSUED-JWT-789"
UPDATE_ARGS = ["--src-url", "https://data.example.com/users", "-t", "users"]
#: JSON nested deeper than Python's JSON decoder can read.
TOO_DEEP = "[" * 1_000_000
#: The escapes that colour text: typer colours its help where it forces a
#: terminal, as with GITHUB_ACTIONS, FORCE_COLOR or PY_COLORS set.
COLOUR = re.compile(r"\x1b\[[0-9;]*m")


class _Server:
    def __init__(self) -> None:
        #: The Authorization header of each request, None when absent.
        self.authorizations: list[str | None] = []
        #: The body of each request.
        self.bodies: list[bytes] = []
        self.url = ""
        #: By path, the status, Content-Type (None for none) and body a POST
        #: answers with, in place of an issued token or an accepted update.
        self.replies: dict[str, tuple[int, str | None, bytes]] = {}


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Server]:
    """A local OPAL server stand-in that records each request's Authorization header and body.

    It answers as POST /token and POST /data/config do.
    """
    recorded = _Server()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            recorded.bodies.append(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            recorded.authorizations.append(self.headers.get("Authorization"))
            if self.path in recorded.replies:
                status, content_type, payload = recorded.replies[self.path]
            else:
                body = {"token": ISSUED_TOKEN} if self.path == "/token" else {"status": "ok"}
                status, content_type = 200, "application/json"
                payload = json.dumps(body).encode()
            self.send_response(status)
            if content_type is not None:
                self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        @override
        def log_message(self, format: str, *args: Any) -> None:
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    recorded.url = f"http://127.0.0.1:{httpd.server_address[1]}"
    # The CLI's requests honour proxy settings, as trust_env does.
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    try:
        yield recorded
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join()


@pytest.fixture
def unreachable_url(monkeypatch: pytest.MonkeyPatch) -> str:
    """The URL of a local port that nothing listens on."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    return f"http://127.0.0.1:{port}"


def _invoke(args: list[str], env: dict[str, str] | None = None, stdin: str | None = None) -> Result:
    # Wide enough that the help's columns do not cut the env var names short.
    unset = {"OPAL_MASTER_TOKEN": None, "OPAL_CLIENT_TOKEN": None, "COLUMNS": "200"}
    return CliRunner().invoke(get_typer_app(), args, env={**unset, **(env or {})}, input=stdin)


def _help(command: str) -> str:
    """``command --help`` as plain text."""
    result = _invoke([command, "--help"])
    assert result.exit_code == 0, result.output
    return COLOUR.sub("", result.stdout)


# --- obtain-token -------------------------------------------------------------


def _obtain(
    server: _Server, *args: str, env: dict[str, str] | None = None, stdin: str | None = None
) -> Result:
    return _invoke(["obtain-token", "--server-url", server.url, *args], env=env, stdin=stdin)


def test_obtain_token_reads_the_master_token_from_the_environment(server: _Server) -> None:
    result = _obtain(server, env={"OPAL_MASTER_TOKEN": MASTER_TOKEN})

    assert result.exit_code == 0, result.output
    assert result.stdout == f"{ISSUED_TOKEN}\n"
    assert result.stderr == ""
    assert server.authorizations == [f"bearer {MASTER_TOKEN}"]


def test_obtain_token_takes_the_master_token_as_an_option(server: _Server) -> None:
    result = _obtain(server, "--master-token", MASTER_TOKEN)

    assert result.exit_code == 0, result.output
    assert result.stdout == f"{ISSUED_TOKEN}\n"
    assert result.stderr == ""
    assert server.authorizations == [f"bearer {MASTER_TOKEN}"]


def test_obtain_token_prompts_for_the_master_token_without_echoing_it(server: _Server) -> None:
    result = _obtain(server, stdin=f"{MASTER_TOKEN}\n")

    assert result.exit_code == 0, result.output
    assert MASTER_TOKEN not in result.output
    # The test runner stands in for the terminal's hidden input by writing a
    # newline to stdout; a real terminal gets it, not stdout.
    assert result.stdout.strip() == ISSUED_TOKEN
    assert result.stderr.startswith("Master token:")
    assert server.authorizations == [f"bearer {MASTER_TOKEN}"]


@pytest.mark.parametrize("entry", NETRC_ENTRIES.values(), ids=NETRC_ENTRIES.keys())
def test_obtain_token_sends_the_master_token_whatever_the_netrc_file_holds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, server: _Server, entry: str
) -> None:
    write_netrc(monkeypatch, tmp_path, entry)

    result = _obtain(server, "--master-token", MASTER_TOKEN)

    assert result.exit_code == 0, result.output
    assert result.stdout == f"{ISSUED_TOKEN}\n"
    assert server.authorizations == [f"bearer {MASTER_TOKEN}"]


def test_obtain_token_without_a_master_token_or_a_terminal_aborts(server: _Server) -> None:
    result = _obtain(server, stdin="")

    assert result.exit_code == 1
    assert server.authorizations == []


@pytest.mark.parametrize(
    "env",
    [{}, {"OPAL_MASTER_TOKEN": "FAKE-OTHER-TOKEN-000"}],
    ids=["alone", "over-the-environment"],
)
def test_obtain_token_still_takes_a_positional_master_token_with_a_warning(
    server: _Server, env: dict[str, str]
) -> None:
    result = _obtain(server, MASTER_TOKEN, env=env)

    assert result.exit_code == 0, result.output
    assert result.stdout == f"{ISSUED_TOKEN}\n"
    assert "deprecated" in result.stderr
    assert "OPAL_MASTER_TOKEN" in result.stderr
    assert MASTER_TOKEN not in result.stderr
    assert server.authorizations == [f"bearer {MASTER_TOKEN}"]


def test_obtain_token_help_documents_the_option_not_the_positional() -> None:
    help_text = _help("obtain-token")

    assert "[OPTIONS] [MASTER_TOKEN (deprecated)]" in help_text
    assert "--master-token" in help_text
    assert "[env var: OPAL_MASTER_TOKEN]" in help_text
    assert "Arguments" not in help_text


# --- obtain-token: refused requests and bad replies ---------------------------


def _json(body: object) -> tuple[str | None, bytes]:
    return "application/json", json.dumps(body).encode()


#: The replies of an OPAL server, or of a proxy in front of it, that refuse
#: the request, and what of each the error on stderr shows.
REFUSALS = {
    "wrong-master-token": (
        401,
        *_json({"detail": {"error": "unauthorized to access this endpoint!"}}),
        "HTTP 401 Unauthorized: unauthorized to access this endpoint!",
    ),
    "no-master-token-on-the-server": (
        503,
        *_json(
            {
                "detail": {
                    "error": "the server has no master token configured; "
                    "set OPAL_AUTH_MASTER_TOKEN to enable this endpoint"
                }
            }
        ),
        (
            "HTTP 503 Service Unavailable: the server has no master token configured; "
            "set OPAL_AUTH_MASTER_TOKEN to enable this endpoint"
        ),
    ),
    "detail-as-text": (
        503,
        *_json({"detail": "opal server was not configured with security"}),
        "HTTP 503 Service Unavailable: opal server was not configured with security",
    ),
    "detail-as-a-list": (
        422,
        *_json({"detail": [{"loc": ["body", "ttl"], "msg": "invalid"}]}),
        'HTTP 422 Unprocessable Content: [{"loc": ["body", "ttl"], "msg": "invalid"}]',
    ),
    "proxy-html-page": (
        502,
        "text/html",
        b"<html>\n  <body><h1>502 Bad Gateway</h1></body>\n</html>\n",
        "HTTP 502 Bad Gateway: <html> <body><h1>502 Bad Gateway</h1></body> </html>",
    ),
    "json-nested-too-deeply": (
        502,
        "application/json",
        TOO_DEEP.encode(),
        f"HTTP 502 Bad Gateway: {'[' * 200}...",
    ),
    "empty-body": (500, None, b"", "HTTP 500 Internal Server Error, with no body"),
}


def _assert_failed_without_traceback(result: Result, *expected: str) -> None:
    """obtain-token exited with 1 and one line on stderr that holds each of ``expected``.

    Nothing is on stdout, and there is no traceback and no master token.
    """
    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit), result.exception
    assert result.stdout == ""
    assert "Traceback" not in result.output
    assert len(result.stderr.splitlines()) == 1, result.stderr
    for text in expected:
        assert text in result.stderr
    assert MASTER_TOKEN not in result.output


@pytest.mark.parametrize("refusal", REFUSALS.values(), ids=REFUSALS)
def test_obtain_token_reports_why_the_server_refused(
    server: _Server, refusal: tuple[int, str | None, bytes, str]
) -> None:
    status, content_type, body, reason = refusal
    server.replies["/token"] = (status, content_type, body)

    result = _obtain(server, "--master-token", MASTER_TOKEN)

    _assert_failed_without_traceback(
        result, f"Could not obtain a token from {server.url}/token", reason
    )
    assert "holds no token" not in result.stderr


def test_obtain_token_shows_only_the_start_of_a_long_error_body(server: _Server) -> None:
    page = "<html>" + "x" * 10_000 + "</html>"
    server.replies["/token"] = (500, "text/html", page.encode())

    result = _obtain(server, "--master-token", MASTER_TOKEN)

    _assert_failed_without_traceback(result, "HTTP 500", "<html>xxx")
    assert "</html>" not in result.stderr
    assert len(result.stderr) < 500


@pytest.mark.parametrize(
    "echo",
    [
        f"bad token {MASTER_TOKEN}",
        f"Authorization: bearer {MASTER_TOKEN}",
        json.dumps({"detail": f"no such token {MASTER_TOKEN}"}),
        "x" * 190 + MASTER_TOKEN,
    ],
    ids=["text", "header", "json-detail", "where-the-body-is-cut"],
)
def test_obtain_token_never_prints_the_master_token_a_reply_echoes(
    server: _Server, echo: str
) -> None:
    server.replies["/token"] = (401, "text/plain", echo.encode())

    result = _obtain(server, "--master-token", MASTER_TOKEN)

    _assert_failed_without_traceback(result, "HTTP 401", "***")
    assert MASTER_TOKEN[:10] not in result.output


@pytest.mark.parametrize(
    "reply",
    [
        ("text/html", b"<html><body>Welcome</body></html>"),
        _json({"access_token": "elsewhere"}),
        _json(["not", "an", "object"]),
        ("application/json", TOO_DEEP.encode()),
        (None, b""),
    ],
    ids=[
        "html-page",
        "no-token-key",
        "not-an-object",
        "nested-too-deeply",
        "empty-body",
    ],
)
def test_obtain_token_reports_a_reply_that_holds_no_token(
    server: _Server, reply: tuple[str | None, bytes]
) -> None:
    content_type, body = reply
    server.replies["/token"] = (200, content_type, body)

    result = _obtain(server, "--master-token", MASTER_TOKEN)

    _assert_failed_without_traceback(
        result, f"Could not obtain a token from {server.url}/token", "HTTP 200 OK"
    )
    assert "holds no token" in result.stderr


def test_obtain_token_reports_a_server_it_cannot_reach(unreachable_url: str) -> None:
    result = _invoke(
        [
            "obtain-token",
            "--server-url",
            unreachable_url,
            "--master-token",
            MASTER_TOKEN,
        ]
    )

    _assert_failed_without_traceback(
        result,
        f"Could not obtain a token from {unreachable_url}/token",
        "Cannot connect to host",
    )


# --- obtain-token: server URLs and options it cannot use ----------------------

URL_PASSWORD = "FAKE-URL-PASSWORD"


def _masked(url: str) -> str:
    """``url`` with ``***`` in place of its user name and password."""
    return url.replace("http://", "http://***@")


@pytest.mark.parametrize(
    "userinfo",
    [f"someone:{URL_PASSWORD}", "someone", f":{URL_PASSWORD}", "someone:FAKE%40URL"],
    ids=["user-and-password", "user", "password", "encoded-password"],
)
def test_obtain_token_refuses_a_server_url_with_credentials(server: _Server, userinfo: str) -> None:
    url = server.url.replace("http://", f"http://{userinfo}@")

    result = _invoke(["obtain-token", "--server-url", url, "--master-token", MASTER_TOKEN])

    _assert_failed_without_traceback(
        result,
        f"Could not obtain a token from {_masked(server.url)}/token",
        "--server-url holds a user name or a password",
        "Authorization header",
    )
    assert "someone" not in result.output
    assert "FAKE" not in result.output
    assert server.bodies == []


def test_obtain_token_refuses_a_server_url_with_credentials_before_the_prompt(
    server: _Server,
) -> None:
    url = server.url.replace("http://", f"http://someone:{URL_PASSWORD}@")

    result = _invoke(["obtain-token", "--server-url", url], stdin=f"{MASTER_TOKEN}\n")

    _assert_failed_without_traceback(result, "--server-url holds a user name or a password")
    assert "Master token" not in result.output
    assert server.bodies == []


@pytest.mark.parametrize(
    "url",
    ["localhost:7002", "ftp://127.0.0.1:7002", "http://[::1", "http://127.0.0.1:99999"],
    ids=["no-scheme", "not-http", "unclosed-bracket", "port-out-of-range"],
)
def test_obtain_token_reports_a_server_url_it_cannot_use(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")

    result = _invoke(["obtain-token", "--server-url", url, "--master-token", MASTER_TOKEN])

    _assert_failed_without_traceback(
        result, "not a valid http or https URL", "--server-url", f"{url}/token"
    )


@pytest.mark.parametrize(
    ("url", "shown"),
    [
        (
            f"http://someone:{URL_PASSWORD}@[::1",
            "Could not obtain a token from http://***@[::1/token",
        ),
        (
            "http://someone:FAKE/URL-PASSWORD@127.0.0.1:7002",
            "Could not obtain a token from http://***@127.0.0.1:7002/token",
        ),
        (
            f"someone:{URL_PASSWORD}@localhost:7002",
            "Could not obtain a token from ***@localhost:7002/token",
        ),
        (
            f"http://127.0.0.1:1/?token={URL_PASSWORD}",
            "Could not obtain a token from http://127.0.0.1:1/?token=***",
        ),
    ],
    ids=["unclosed-bracket", "slash-in-password", "no-scheme", "token-in-query"],
)
def test_obtain_token_masks_the_credentials_of_a_server_url_it_cannot_use(
    monkeypatch: pytest.MonkeyPatch, url: str, shown: str
) -> None:
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")

    result = _invoke(["obtain-token", "--server-url", url, "--master-token", MASTER_TOKEN])

    _assert_failed_without_traceback(result, shown)
    assert "FAKE" not in result.output
    assert "someone" not in result.output


def test_obtain_token_sends_the_claims_given_as_json(server: _Server) -> None:
    result = _obtain(server, "--master-token", MASTER_TOKEN, "--claims", '{"tenant": "t1"}')

    assert result.exit_code == 0, result.output
    assert result.stdout == f"{ISSUED_TOKEN}\n"
    [body] = server.bodies
    assert json.loads(body)["claims"] == {"tenant": "t1"}


@pytest.mark.parametrize(
    ("claims", "reason"),
    [
        ("{'FAKE-CLAIM': 1}", "--claims is not valid JSON"),
        ('["FAKE-CLAIM"]', "--claims must be a JSON object"),
        (TOO_DEEP + '"FAKE-CLAIM"', "--claims is nested too deeply to read as JSON"),
    ],
    ids=["not-json", "not-an-object", "nested-too-deeply"],
)
def test_obtain_token_reports_claims_it_cannot_send(
    server: _Server, claims: str, reason: str
) -> None:
    result = _obtain(server, "--master-token", MASTER_TOKEN, "--claims", claims)

    _assert_failed_without_traceback(result, reason)
    assert "FAKE-CLAIM" not in result.output
    assert server.bodies == []


@pytest.mark.parametrize(
    ("ttl", "reason"),
    [
        (["5", "years"], "--ttl unit must be one of weeks, days, hours"),
        (["10000000000", "days"], "--ttl is too long"),
    ],
    ids=["unknown-unit", "too-long"],
)
def test_obtain_token_reports_a_ttl_it_cannot_use(
    server: _Server, ttl: list[str], reason: str
) -> None:
    result = _obtain(server, "--master-token", MASTER_TOKEN, "--ttl", *ttl)

    _assert_failed_without_traceback(result, reason)
    assert server.bodies == []


# --- publish-data-update -----------------------------------------------------


def _publish(server: _Server, *args: str, env: dict[str, str] | None = None) -> Result:
    return _invoke(
        ["publish-data-update", "--server-url", server.url, *UPDATE_ARGS, *args],
        env=env,
    )


def test_publish_reads_the_client_token_from_the_environment(server: _Server) -> None:
    result = _publish(server, env={"OPAL_CLIENT_TOKEN": CLIENT_TOKEN})

    assert result.exit_code == 0, result.output
    assert "Event Published Successfully" in result.stdout
    assert result.stderr == ""
    assert server.authorizations == [f"bearer {CLIENT_TOKEN}"]


def test_publish_takes_the_client_token_as_an_option(server: _Server) -> None:
    result = _publish(server, "--token", CLIENT_TOKEN)

    assert result.exit_code == 0, result.output
    assert result.stderr == ""
    assert server.authorizations == [f"bearer {CLIENT_TOKEN}"]


def test_publish_without_a_client_token_sends_no_authorization(server: _Server) -> None:
    result = _publish(server)

    assert result.exit_code == 0, result.output
    assert "Event Published Successfully" in result.stdout
    assert server.authorizations == [None]


@pytest.mark.parametrize("entry", NETRC_ENTRIES.values(), ids=NETRC_ENTRIES.keys())
def test_publish_sends_the_client_token_whatever_the_netrc_file_holds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, server: _Server, entry: str
) -> None:
    write_netrc(monkeypatch, tmp_path, entry)

    result = _publish(server, "--token", CLIENT_TOKEN)

    assert result.exit_code == 0, result.output
    assert "Event Published Successfully" in result.stdout
    assert server.authorizations == [f"bearer {CLIENT_TOKEN}"]


def test_publish_without_a_client_token_sends_the_netrc_file_s_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, server: _Server
) -> None:
    write_netrc(monkeypatch, tmp_path, NETRC_ENTRIES["host"])

    result = _publish(server)

    assert result.exit_code == 0, result.output
    assert server.authorizations == [encode_basic_auth(NETRC_USER, NETRC_PASSWORD)]


def test_publish_without_a_client_token_follows_a_redirect_through_the_proxy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """As before: each URL takes the proxy, and its credentials, that the environment gives it.

    Mutation: with the proxy options of the server's URL kept for the redirect, aiohttp dropped
    the proxy's credentials of the http request at the other origin, and the proxy answered 407.
    """
    clear_proxy_env(monkeypatch)
    write_netrc(monkeypatch, tmp_path, "")
    redirects = {"first.example.invalid": "http://second.example.invalid/data/config"}
    with redirecting_proxy(redirects, b'{"status": "ok"}', "application/json") as proxy:
        monkeypatch.setenv("HTTP_PROXY", str(proxy.url))
        result = _invoke(
            ["publish-data-update", "--server-url", "http://first.example.invalid", *UPDATE_ARGS]
        )

    assert result.exit_code == 0, result.output
    assert proxy.requests == [
        ProxiedRequest("POST", "first.example.invalid", None, PROXY_AUTHORIZATION),
        ProxiedRequest("POST", "second.example.invalid", None, PROXY_AUTHORIZATION),
    ]


def test_publish_still_takes_a_positional_client_token_with_a_warning(server: _Server) -> None:
    result = _invoke(
        ["publish-data-update", CLIENT_TOKEN, "--server-url", server.url, *UPDATE_ARGS]
    )

    assert result.exit_code == 0, result.output
    assert "deprecated" in result.stderr
    assert "OPAL_CLIENT_TOKEN" in result.stderr
    assert CLIENT_TOKEN not in result.stderr
    assert server.authorizations == [f"bearer {CLIENT_TOKEN}"]


def test_publish_help_documents_the_option_not_the_positional() -> None:
    help_text = _help("publish-data-update")

    assert "[OPTIONS] [TOKEN (deprecated)]" in help_text
    assert "--token" in help_text
    assert "[env var: OPAL_CLIENT_TOKEN]" in help_text
    assert "Arguments" not in help_text


def test_publish_sends_the_entries_given_as_json(server: _Server) -> None:
    entries = [
        {"url": "https://data.example.com/users", "topics": ["users"]},
        {"url": "https://data.example.com/roles", "topics": ["roles"]},
    ]

    result = _invoke(
        [
            "publish-data-update",
            "--server-url",
            server.url,
            "--entries",
            json.dumps(entries),
        ]
    )

    assert result.exit_code == 0, result.output
    assert "Event Published Successfully" in result.stdout
    [body] = server.bodies
    sent = json.loads(body)["entries"]
    assert [(entry["url"], entry["topics"]) for entry in sent] == [
        ("https://data.example.com/users", ["users"]),
        ("https://data.example.com/roles", ["roles"]),
    ]


def _publish_single_entry(server: _Server, *topic_args: str) -> Result:
    source = ["--src-url", "https://data.example.com/users"]
    return _invoke(["publish-data-update", "--server-url", server.url, *source, *topic_args])


def _sent_entry(server: _Server) -> dict[str, Any]:
    [body] = server.bodies
    [entry] = json.loads(body)["entries"]
    return entry


def test_publish_a_single_entry_without_a_topic_publishes_on_policy_data(server: _Server) -> None:
    result = _publish_single_entry(server)

    assert result.exit_code == 0, result.output
    assert "Event Published Successfully" in result.stdout
    assert result.stderr == ""
    entry = _sent_entry(server)
    assert (entry["url"], entry["topics"]) == (
        "https://data.example.com/users",
        ["policy_data"],
    )
    assert "topics=['policy_data']" in result.stdout


def test_publish_a_single_entry_on_each_topic_given(server: _Server) -> None:
    result = _publish_single_entry(server, "-t", "a", "--topic", "b")

    assert result.exit_code == 0, result.output
    assert _sent_entry(server)["topics"] == ["a", "b"]


def test_publish_help_says_a_single_entry_without_a_topic_goes_to_policy_data() -> None:
    # The option's help wraps inside the box that typer draws around it.
    help_text = re.sub(r"[│\s]+", " ", _help("publish-data-update"))

    assert "without --topic, the entry is published on policy_data" in help_text


# --- publish-data-update: refused updates, unreachable servers, bad input ----

UPDATE_ROUTE = "/data/config"

#: The replies of an OPAL server that refuse an update, and what of each the
#: error on stderr shows. REFUSALS has the replies without a JSON detail: both
#: commands describe a reply with the same function.
UPDATE_REFUSALS = {
    "invalid-token": (
        401,
        *_json({"detail": {"error": "Bearer token is not valid!"}}),
        "HTTP 401 Unauthorized: Bearer token is not valid!",
    ),
    "topics-outside-the-token-scopes": (
        403,
        *_json({"detail": "This token may publish only on its own scopes' topics"}),
        "HTTP 403 Forbidden: This token may publish only on its own scopes' topics",
    ),
    "invalid-update": (
        422,
        *_json({"detail": [{"loc": ["body", "entries"], "msg": "invalid"}]}),
        'HTTP 422 Unprocessable Content: [{"loc": ["body", "entries"], "msg": "invalid"}]',
    ),
}


def _assert_publish_failed(result: Result, *expected: str) -> None:
    """publish-data-update exited with 1 and one line on stderr that holds each of ``expected``.

    There is no traceback and no client token.
    """
    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit), result.exception
    assert "Traceback" not in result.output
    assert "Event Published Successfully" not in result.stdout
    assert len(result.stderr.splitlines()) == 1, result.stderr
    for text in expected:
        assert text in result.stderr
    assert CLIENT_TOKEN not in result.output


@pytest.mark.parametrize("refusal", UPDATE_REFUSALS.values(), ids=UPDATE_REFUSALS)
def test_publish_reports_why_the_server_refused_the_update(
    server: _Server, refusal: tuple[int, str | None, bytes, str]
) -> None:
    status, content_type, body, reason = refusal
    server.replies[UPDATE_ROUTE] = (status, content_type, body)

    result = _publish(server, "--token", CLIENT_TOKEN)

    _assert_publish_failed(
        result, f"Could not publish the update to {server.url}{UPDATE_ROUTE}", reason
    )
    assert "{res.status}" not in result.output


def test_publish_never_prints_the_client_token_a_reply_echoes(server: _Server) -> None:
    echo = f"Authorization: bearer {CLIENT_TOKEN}"
    server.replies[UPDATE_ROUTE] = (401, "text/plain", echo.encode())

    result = _publish(server, "--token", CLIENT_TOKEN)

    _assert_publish_failed(result, "HTTP 401", "bearer ***")


def test_publish_reports_a_server_it_cannot_reach(unreachable_url: str) -> None:
    result = _invoke(
        [
            "publish-data-update",
            "--server-url",
            unreachable_url,
            *UPDATE_ARGS,
            "--token",
            CLIENT_TOKEN,
        ]
    )

    _assert_publish_failed(
        result, f"Could not publish the update to {unreachable_url}{UPDATE_ROUTE}"
    )


@pytest.mark.parametrize(
    "url",
    ["localhost:7002", "ftp://127.0.0.1:7002", "http://[::1", "http://127.0.0.1:99999"],
    ids=["no-scheme", "not-http", "unclosed-bracket", "port-out-of-range"],
)
def test_publish_reports_a_server_url_it_cannot_use(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")

    result = _invoke(["publish-data-update", "--server-url", url, *UPDATE_ARGS])

    _assert_publish_failed(result, "--server-url", f"{url}{UPDATE_ROUTE}")


def test_publish_masks_the_credentials_of_a_server_url_it_cannot_use(unreachable_url: str) -> None:
    url = unreachable_url.replace("http://", "http://someone:FAKE-URL-PASSWORD@")

    result = _invoke(
        [
            "publish-data-update",
            "--server-url",
            url,
            *UPDATE_ARGS,
            "--token",
            CLIENT_TOKEN,
        ]
    )

    _assert_publish_failed(result, "Could not publish the update to http://***@")
    assert "FAKE-URL-PASSWORD" not in result.output


def test_publish_without_entries_or_a_source_url_publishes_nothing(server: _Server) -> None:
    result = _invoke(["publish-data-update", "--server-url", server.url])

    _assert_publish_failed(result, "--entries", "--src-url")
    assert server.bodies == []


@pytest.mark.parametrize(
    ("args", "option"),
    [
        (["--entries", "[{'url': 'https://data.example.com/users'}]"], "--entries"),
        ([*UPDATE_ARGS, "--data", "{not json"], "--data"),
        ([*UPDATE_ARGS, "--src-config", "headers=FAKE-SOURCE-SECRET"], "--src-config"),
    ],
    ids=["entries", "data", "src-config"],
)
def test_publish_reports_an_option_that_is_not_json(
    server: _Server, args: list[str], option: str
) -> None:
    result = _invoke(["publish-data-update", "--server-url", server.url, *args])

    _assert_publish_failed(result, f"{option} is not valid JSON")
    assert "FAKE-SOURCE-SECRET" not in result.output
    assert server.bodies == []


@pytest.mark.parametrize(
    ("args", "option"),
    [
        (["--entries", TOO_DEEP], "--entries"),
        ([*UPDATE_ARGS, "--data", TOO_DEEP], "--data"),
        ([*UPDATE_ARGS, "--src-config", TOO_DEEP], "--src-config"),
    ],
    ids=["entries", "data", "src-config"],
)
def test_publish_reports_an_option_nested_too_deeply(
    server: _Server, args: list[str], option: str
) -> None:
    result = _invoke(["publish-data-update", "--server-url", server.url, *args])

    _assert_publish_failed(result, f"{option} is nested too deeply to read as JSON")
    assert server.bodies == []


@pytest.mark.parametrize(
    ("args", "reason"),
    [
        (
            ["--entries", json.dumps({"url": "https://data.example.com/users"})],
            "--entries must be a JSON list",
        ),
        (
            [
                "--entries",
                json.dumps(
                    [
                        {
                            "topics": ["users"],
                            "config": {"headers": {"Authorization": "FAKE-SOURCE-SECRET"}},
                        }
                    ]
                ),
            ],
            "entries.0.url (missing)",
        ),
        ([*UPDATE_ARGS, "--save-method", "POST"], "data (value_error)"),
    ],
    ids=["entries-not-a-list", "entry-without-a-url", "unknown-save-method"],
)
def test_publish_reports_an_update_it_cannot_build(
    server: _Server, args: list[str], reason: str
) -> None:
    result = _invoke(["publish-data-update", "--server-url", server.url, *args])

    _assert_publish_failed(result, reason)
    assert "FAKE-SOURCE-SECRET" not in result.output
    assert server.bodies == []
