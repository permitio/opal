"""opal-server refuses to start without a public key, unless authentication is off on purpose.

Without ``OPAL_AUTH_PUBLIC_KEY`` every route and ``/ws`` would take requests
without a token. The server stops at startup instead, with an error naming
both ways out: set the keys, or set ``OPAL_AUTH_DISABLED=true`` for local
use. ``OPAL_AUTH_DISABLED=true`` with a public key set is a contradiction,
and stops it too. With the opt-out and no key it starts as before, with its
WARNING that authentication is off. A server given a signer of its own is
not checked.

Only running the server refuses: ``opal-server run`` stops before it starts
an engine, and a server that gunicorn or uvicorn starts stops with the error
in its log, with the default ``OPAL_LOG_MODULE_EXCLUDE_LIST``: one ERROR line,
no Traceback, and exit code 3, which both engines take as a start that cannot
succeed. Any other setting the server refuses at start ends it the same way.
With scopes on, gunicorn's master refuses before the scope preload clones
anything (preload_refusals_test.py). The other commands work without keys.

``OPAL_AUTH_SIGNING_KID`` and ``OPAL_AUTH_VERIFICATION_KEYS`` (a JWKS of
further public keys) reach the server's signer, and further keys it cannot
use stop it the same ways, before a worker starts.

``OPAL_AUTH_PRIVATE_KEY`` and ``OPAL_AUTH_PUBLIC_KEY`` must be one key pair:
a pair whose keys do not match, or one key without the other, stops the
server with one ERROR that names both settings, and under an engine with
exit code 3.
"""

import base64
import json
import re
import threading
import time
from collections.abc import Iterator
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, override
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from jwt.algorithms import get_default_algorithms
from opal_common.authentication.types import JWTAlgorithm
from opal_common.config import opal_common_config
from opal_common.start_refusal import StartRefusedError
from opal_common.tests.keyless_start import (
    COLOUR,
    REPO_ROOT,
    error_lines,
    first_answer,
    free_port,
    keyless_env,
    run,
)
from opal_common.tests.log_capture import capture_records
from opal_server.config import opal_server_config
from opal_server.server import OpalServer
from opal_server.tests.scoped_topic_subscriptions_test import PRIVATE_KEY
from opal_server.tests.token_route_master_token_test import _signer
from opal_server.tests.webhook_secret_required_test import key_files

_NO_KEY = "Cannot start: OPAL_AUTH_PUBLIC_KEY is not set"
_CONTRADICTION = "Cannot start: OPAL_AUTH_DISABLED=true turns authentication off"
_CANNOT_VERIFY_ES256 = (
    "The public key (OPAL_AUTH_PUBLIC_KEY) cannot verify tokens signed with ES256"
)
_CLI = ["-c", "from opal_server.cli import cli; cli()"]

#: A further public key, in OPAL_AUTH_VERIFICATION_KEYS with kid ``b``.
FURTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_SYMMETRIC_SECRET = base64.urlsafe_b64encode(b"0" * 32).rstrip(b"=").decode()
_SYMMETRIC_REFUSAL = "OPAL_AUTH_VERIFICATION_KEYS: key 's' is a symmetric key"
_REPEATED_KID_REFUSAL = "OPAL_AUTH_VERIFICATION_KEYS has two keys with kid 'b'"
_NOT_ONE_PAIR = "Cannot start: OPAL_AUTH_PRIVATE_KEY and OPAL_AUTH_PUBLIC_KEY are not one key pair"
_NO_PRIVATE_KEY = "Cannot start: OPAL_AUTH_PUBLIC_KEY is set, but OPAL_AUTH_PRIVATE_KEY"
_NO_PUBLIC_KEY = "Cannot start: OPAL_AUTH_PRIVATE_KEY is set, but OPAL_AUTH_PUBLIC_KEY"
#: FURTHER_KEY's public key as OPAL_AUTH_PUBLIC_KEY takes it in an environment.
_FURTHER_PUBLIC_KEY = (
    FURTHER_KEY.public_key()
    .public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH)
    .decode()
)
EC_KEY = ec.generate_private_key(ec.SECP256R1())


def _further_jwk(kid: str) -> dict[str, Any]:
    jwk = get_default_algorithms()["RS256"].to_jwk(FURTHER_KEY.public_key(), as_dict=True)
    return {**jwk, "kid": kid, "alg": "RS256"}


def _jwks(*keys: dict[str, Any]) -> str:
    return json.dumps({"keys": list(keys)})


_SYMMETRIC_KEYS = _jwks({"kty": "oct", "k": _SYMMETRIC_SECRET, "kid": "s", "alg": "HS256"})
_REPEATED_KID_KEYS = _jwks(_further_jwk("b"), _further_jwk("b"))


pytestmark = pytest.mark.usefixtures("keep_log_sinks")


def _settings(monkeypatch: pytest.MonkeyPatch, *, with_keys: bool, auth_disabled: bool) -> None:
    monkeypatch.setattr(opal_server_config, "AUTH_PRIVATE_KEY", PRIVATE_KEY if with_keys else None)
    monkeypatch.setattr(
        opal_common_config,
        "AUTH_PUBLIC_KEY",
        PRIVATE_KEY.public_key() if with_keys else None,
    )
    monkeypatch.setattr(opal_common_config, "AUTH_DISABLED", auth_disabled)


def _server(**kwargs: Any) -> OpalServer:
    return OpalServer(
        init_policy_watcher=False,
        init_publisher=False,
        broadcaster_uri=None,
        enable_jwks_endpoint=False,
        master_token="master",
        **kwargs,
    )


def test_without_a_public_key_the_server_refuses_to_start(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch, with_keys=False, auth_disabled=False)

    with capture_records() as logs, pytest.raises(ValueError, match=re.escape(_NO_KEY)) as refusal:
        _server()

    message = str(refusal.value)
    assert message.startswith(_NO_KEY)
    assert "OPAL_AUTH_PRIVATE_KEY and OPAL_AUTH_PUBLIC_KEY" in message
    assert "OPAL_AUTH_DISABLED=true" in message
    [logged] = [r for r in logs.deployed if r["message"] == message]
    assert logged["level"].name == "ERROR"


def test_auth_disabled_with_a_public_key_refuses_to_start(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch, with_keys=True, auth_disabled=True)

    with (
        capture_records() as logs,
        pytest.raises(ValueError, match=re.escape(_CONTRADICTION)) as refusal,
    ):
        _server()

    message = str(refusal.value)
    assert message.startswith(_CONTRADICTION)
    assert "OPAL_AUTH_PUBLIC_KEY is set" in message
    [logged] = [r for r in logs.deployed if r["message"] == message]
    assert logged["level"].name == "ERROR"


def test_auth_disabled_without_a_key_starts_with_authentication_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _settings(monkeypatch, with_keys=False, auth_disabled=True)

    with capture_records() as logs:
        server = _server()

    assert not server.signer.enabled
    [warning] = [r for r in logs.deployed if r["message"].startswith("Authentication is off:")]
    assert warning["level"].name == "WARNING"


def test_with_keys_the_server_starts_with_authentication_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _settings(monkeypatch, with_keys=True, auth_disabled=False)

    assert _server().signer.enabled


def test_a_signer_passed_in_is_not_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch, with_keys=False, auth_disabled=False)

    assert not _server(signer=_signer(with_keys=False)).signer.enabled


def _key_set_settings(
    monkeypatch: pytest.MonkeyPatch, signing_kid: str | None, verification_keys: str | None
) -> None:
    monkeypatch.setattr(opal_common_config, "AUTH_SIGNING_KID", signing_kid)
    monkeypatch.setattr(opal_common_config, "AUTH_VERIFICATION_KEYS", verification_keys)


def test_the_server_signs_and_verifies_with_its_key_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _settings(monkeypatch, with_keys=True, auth_disabled=False)
    _key_set_settings(monkeypatch, "a", _jwks(_further_jwk("b")))
    signer = _server().signer
    now = int(time.time())
    claims = {
        "aud": opal_common_config.AUTH_JWT_AUDIENCE,
        "iss": opal_common_config.AUTH_JWT_ISSUER,
        "exp": now + 60,
    }
    further = jwt.encode(claims, FURTHER_KEY, algorithm="RS256", headers={"kid": "b"})

    token = signer.sign(uuid4(), token_lifetime=timedelta(minutes=1))

    assert jwt.get_unverified_header(token)["kid"] == "a"
    assert signer.verify(token)
    assert signer.verify(further)
    assert [key["kid"] for key in signer.get_jwks()["keys"]] == ["a", "b"]


@pytest.mark.parametrize(
    ("verification_keys", "refusal"),
    [
        (_SYMMETRIC_KEYS, _SYMMETRIC_REFUSAL),
        (_REPEATED_KID_KEYS, _REPEATED_KID_REFUSAL),
    ],
    ids=["kty oct", "repeated kid"],
)
def test_further_keys_it_cannot_use_stop_the_server_with_one_error(
    monkeypatch: pytest.MonkeyPatch, verification_keys: str, refusal: str
) -> None:
    """The start check refuses further keys it cannot use, with one ERROR, before the signer.

    It refuses before the signer is built: the signer's own refusal would be
    logged a second time where an engine starts the server (opal_server.main).
    """
    _settings(monkeypatch, with_keys=True, auth_disabled=False)
    _key_set_settings(monkeypatch, None, verification_keys)

    with capture_records() as logs, pytest.raises(StartRefusedError) as refused:
        _server()

    message = str(refused.value)
    assert message.startswith(refusal)
    assert _SYMMETRIC_SECRET not in message
    [logged] = [r for r in logs.deployed if r["level"].name == "ERROR"]
    assert logged["message"] == message


@pytest.mark.parametrize(
    ("private_key", "public_key", "algorithm", "auth_disabled", "refusal"),
    [
        (PRIVATE_KEY, FURTHER_KEY.public_key(), "RS256", False, _NOT_ONE_PAIR),
        (PRIVATE_KEY, EC_KEY.public_key(), "ES256", False, _NOT_ONE_PAIR),
        (None, PRIVATE_KEY.public_key(), "RS256", False, _NO_PRIVATE_KEY),
        (PRIVATE_KEY, None, "RS256", True, _NO_PUBLIC_KEY),
    ],
    ids=["another pair", "another key type", "no private key", "no public key"],
)
def test_keys_that_are_not_one_pair_stop_the_server_with_one_error(
    monkeypatch: pytest.MonkeyPatch,
    *,
    private_key: rsa.RSAPrivateKey | None,
    public_key: rsa.RSAPublicKey | ec.EllipticCurvePublicKey | None,
    algorithm: str,
    auth_disabled: bool,
    refusal: str,
) -> None:
    """The ERROR and the refusal name both key settings, and the refusal is a StartRefusedError.

    opal_server.main ends a StartRefusedError with exit code 3.

    Mutation: without the key pair check, a pair of two types ends the start
    with a TypeError; a pair of one type that does not match, with an
    exception that is not a ValueError, which uvicorn's workers end on with
    exit code 1 and are started again without end.
    """
    _settings(monkeypatch, with_keys=True, auth_disabled=auth_disabled)
    monkeypatch.setattr(opal_server_config, "AUTH_PRIVATE_KEY", private_key)
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", public_key)
    monkeypatch.setattr(opal_common_config, "AUTH_JWT_ALGORITHM", JWTAlgorithm(algorithm))

    with capture_records() as logs, pytest.raises(StartRefusedError) as refused:
        _server()

    message = str(refused.value)
    assert message.startswith(refusal)
    [logged] = [r for r in logs.deployed if r["level"].name == "ERROR"]
    assert logged["message"] == message


@pytest.mark.parametrize(
    ("settings", "with_keys", "expected"),
    [
        ({}, False, (_NO_KEY, "OPAL_AUTH_DISABLED=true")),
        ({"OPAL_AUTH_JWT_ALGORITHM": "ES256"}, True, (_CANNOT_VERIFY_ES256,)),
        (
            {"OPAL_AUTH_VERIFICATION_KEYS": _SYMMETRIC_KEYS},
            True,
            (_SYMMETRIC_REFUSAL,),
        ),
        ({"OPAL_AUTH_PUBLIC_KEY": _FURTHER_PUBLIC_KEY}, True, (_NOT_ONE_PAIR,)),
        ({"OPAL_AUTH_PUBLIC_KEY": _FURTHER_PUBLIC_KEY}, False, (_NO_PRIVATE_KEY,)),
        (
            {"OPAL_AUTH_REVOKED_TOKEN_IDS": "[1"},
            True,
            ("Cannot start: OPAL_AUTH_REVOKED_TOKEN_IDS starts with '['",),
        ),
    ],
    ids=[
        "no keys",
        "key cannot verify",
        "further keys",
        "key pair mismatch",
        "no private key",
        "revoked token ids",
    ],
)
def test_opal_server_run_with_two_workers_exits_with_the_error_on_stderr(
    *, settings: dict[str, str], with_keys: bool, expected: tuple[str, ...], tmp_path: Path
) -> None:
    """`opal-server run` with two workers exits at once, with the refusal on stderr.

    With two workers, which uvicorn starts again each time one stops at
    startup, only a refusal before the engine starts ends the command: at
    once, with the refusal on stderr, which never repeats the secret of a
    symmetric key in OPAL_AUTH_VERIFICATION_KEYS.

    Mutation: without the key check in ``run``, or without the key set in
    ``public_key_refusal``, ``run`` starts uvicorn, whose workers each stop on
    the key and are started again without end.
    """
    env = keyless_env(
        **{**(key_files(tmp_path) if with_keys else {}), **settings},
        OPAL_SERVER_WORKER_COUNT="2",
        OPAL_SERVER_HOST="127.0.0.1",
        OPAL_SERVER_BIND_PORT=str(free_port()),
    )

    result = run([*_CLI, "run"], env, tmp_path)

    assert result.returncode == 1, result.stderr
    for text in expected:
        assert text in result.stderr
    assert _SYMMETRIC_SECRET not in result.stderr
    assert "Traceback" not in result.stderr
    assert "Starting OPAL Server" not in result.stdout


@pytest.mark.parametrize("engine", ["uvicorn", "gunicorn"])
def test_opal_server_run_fails_when_its_two_workers_refuse_to_start(
    engine: str, tmp_path: Path
) -> None:
    """A setting that only a worker checks ends the command with the workers' exit code.

    Mutation: uvicorn.run returns once its workers stopped, and the command ends with 0.
    """
    env = keyless_env(
        **key_files(tmp_path),
        OPAL_CLIENT_LOAD_LIMIT_NOTATION="lots",
        OPAL_SERVER_WORKER_COUNT="2",
        OPAL_SERVER_HOST="127.0.0.1",
        OPAL_SERVER_BIND_PORT=str(free_port()),
    )

    result = run([*_CLI, "run", "--engine-type", engine], env, tmp_path)

    assert result.returncode == 3, result.stderr
    assert "Cannot start: OPAL_CLIENT_LOAD_LIMIT_NOTATION='lots'" in result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize("engine", ["uvicorn", "gunicorn"])
def test_opal_server_run_gives_its_options_to_both_workers(engine: str, tmp_path: Path) -> None:
    """The options turn authentication on, which the variable turns off.

    uvicorn starts each of two workers as a new process, and gunicorn's import
    the app themselves: a route that needs a token refuses a request without
    one, and no log shows a secret option.

    Mutation: without the export in ``run``, the workers read the variable
    alone, and the route answers 200.
    """
    port = free_port()
    keys = key_files(tmp_path)
    options = {
        "--auth-disabled": "false",
        "--auth-private-key": keys["OPAL_AUTH_PRIVATE_KEY"],
        "--auth-public-key": keys["OPAL_AUTH_PUBLIC_KEY"],
        "--auth-master-token": "master-token-option",
        "--server-worker-count": "2",
        "--server-host": "127.0.0.1",
        "--server-bind-port": str(port),
    }
    arguments = [text for option in options.items() for text in option]
    env = keyless_env(OPAL_AUTH_DISABLED="true", OPAL_REPO_WATCHER_ENABLED="false")

    status, stderr = first_answer(
        [*_CLI, *arguments, "run", "--engine-type", engine],
        env,
        tmp_path,
        f"http://127.0.0.1:{port}/data/config",
    )

    assert status == 401, stderr
    assert "master-token-option" not in stderr


@pytest.mark.parametrize(
    "engine",
    [
        [
            "-m",
            "gunicorn",
            "-k",
            "uvicorn_worker.UvicornWorker",
            "-c",
            str(REPO_ROOT / "scripts" / "gunicorn_conf.py"),
            "--workers",
            "1",
            "opal_server.main:app",
        ],
        ["-m", "uvicorn", "opal_server.main:app"],
    ],
    ids=["gunicorn", "uvicorn"],
)
def test_under_an_engine_the_error_is_in_the_log_on_stderr(
    engine: list[str], tmp_path: Path
) -> None:
    """Under an engine, the refusal is in the log on stderr once, with exit code 3.

    Mutation: without the exit in opal_server.main, the worker ends with a
    Traceback (and uvicorn with exit code 1); logging the refusal there again
    puts it in the log twice.
    """
    port = str(free_port())
    bind = ["-b", f"127.0.0.1:{port}"] if "gunicorn" in engine else ["--port", port]

    result = run([*engine, *bind], keyless_env(), tmp_path)

    assert result.returncode == 3, result.stderr
    refusals = [line for line in error_lines(result.stderr) if _NO_KEY in line]
    assert len(refusals) == 1, result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize(
    "engine",
    [
        [
            "-m",
            "gunicorn",
            "-k",
            "uvicorn_worker.UvicornWorker",
            "-c",
            str(REPO_ROOT / "scripts" / "gunicorn_conf.py"),
            "--workers",
            "2",
            "opal_server.main:app",
        ],
        ["-m", "uvicorn", "opal_server.main:app", "--workers", "2"],
    ],
    ids=["gunicorn", "uvicorn"],
)
def test_under_an_engine_valid_settings_start_the_server(engine: list[str], tmp_path: Path) -> None:
    """RSA keys for RS256, with two workers: the server answers ``GET /``, and its log has no ERROR.

    Mutation: a key check that refuses a key able to verify the algorithm,
    or an exit in opal_server.main on a start nothing refused, ends the
    server before it answers.
    """
    port = free_port()
    bind = ["-b", f"127.0.0.1:{port}"] if "gunicorn" in engine else ["--port", str(port)]
    env = keyless_env(
        **key_files(tmp_path),
        OPAL_AUTH_JWT_ALGORITHM="RS256",
        OPAL_REPO_WATCHER_ENABLED="false",
    )

    status, stderr = first_answer([*engine, *bind], env, tmp_path, f"http://127.0.0.1:{port}/")

    assert status == 200, stderr
    assert error_lines(stderr) == [], stderr


@pytest.mark.parametrize(
    ("settings", "refusal"),
    [
        ({"OPAL_AUTH_JWT_ALGORITHM": "ES256"}, _CANNOT_VERIFY_ES256),
        (
            {"OPAL_CLIENT_LOAD_LIMIT_NOTATION": "lots"},
            "Cannot start: OPAL_CLIENT_LOAD_LIMIT_NOTATION='lots' is not a rate limit",
        ),
        (
            {"OPAL_AUTH_REVOKED_TOKEN_IDS": "a1;b2"},
            "Cannot start: OPAL_AUTH_REVOKED_TOKEN_IDS holds an id",
        ),
        (
            {"OPAL_MAX_REQUEST_BODY_BYTES": "-1"},
            "Cannot start: OPAL_MAX_REQUEST_BODY_BYTES is -1",
        ),
        (
            {"OPAL_AUTH_VERIFICATION_KEYS": _REPEATED_KID_KEYS},
            _REPEATED_KID_REFUSAL,
        ),
        ({"OPAL_AUTH_PUBLIC_KEY": _FURTHER_PUBLIC_KEY}, _NOT_ONE_PAIR),
    ],
    ids=[
        "key cannot verify",
        "load limit",
        "revoked token ids",
        "request body limit",
        "further keys",
        "key pair mismatch",
    ],
)
def test_under_uvicorn_each_refusal_is_one_error_line_and_exit_code_3(
    settings: dict[str, str], refusal: str, tmp_path: Path
) -> None:
    """A server with keys that refuses one setting at start logs the refusal once.

    Whether its check logs the refusal or not, the log has it once, with no
    Traceback.

    Mutation: without the exit in opal_server.main, uvicorn ends with a
    Traceback and exit code 1; with a check's own ERROR and the module's
    both, the refusal is in the log twice.
    """
    env = keyless_env(**{**key_files(tmp_path), **settings})
    uvicorn = ["-m", "uvicorn", "opal_server.main:app", "--port", str(free_port())]

    result = run(uvicorn, env, tmp_path)

    assert result.returncode == 3, result.stderr
    refusals = [line for line in error_lines(result.stderr) if refusal in line]
    assert len(refusals) == 1, result.stderr
    assert "Traceback" not in result.stderr


def test_with_debug_logs_an_error_no_check_logged_has_its_traceback(tmp_path: Path) -> None:
    """A ValueError no check logged stops the app with one ERROR, and at DEBUG its Traceback.

    A ValueError that stops the app's creation and that no check logged,
    as a bug's would be: one ERROR line still, and with
    ``OPAL_LOG_LEVEL=DEBUG`` its Traceback, which says where it was raised.

    Mutation: without the DEBUG record in ``exit_refused``, no log says
    where.
    """
    env = keyless_env(
        **key_files(tmp_path),
        OPAL_MAX_REQUEST_BODY_BYTES="-1",
        OPAL_LOG_LEVEL="DEBUG",
    )
    uvicorn = ["-m", "uvicorn", "opal_server.main:app", "--port", str(free_port())]

    result = run(uvicorn, env, tmp_path)

    assert result.returncode == 3, result.stderr
    refusal = "Cannot start: OPAL_MAX_REQUEST_BODY_BYTES is -1"
    refusals = [line for line in error_lines(result.stderr) if refusal in line]
    assert len(refusals) == 1, result.stderr
    output = COLOUR.sub("", result.stderr)
    assert "Traceback" in output, output
    assert "in configure_request_body_limit" in output, output


class _TokenRoute(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        self.rfile.read(int(self.headers["Content-Length"]))
        body = json.dumps({"token": "issued-token"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @override
    def log_message(self, format: str, *args: Any) -> None:
        pass


@pytest.fixture
def token_route() -> Iterator[str]:
    """The URL of a stand-in for a server's ``POST /token``."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _TokenRoute)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    "command",
    [["print-config"], ["generate-secret"], ["run", "--help"]],
    ids=" ".join,
)
def test_other_commands_work_without_keys(command: list[str], tmp_path: Path) -> None:
    result = run([*_CLI, *command], keyless_env(), tmp_path)

    assert result.returncode == 0, result.stderr
    assert "Cannot start" not in result.stderr


def test_obtain_token_works_without_keys(token_route: str, tmp_path: Path) -> None:
    command = ["obtain-token", "--master-token", "master", "--server-url", token_route]

    result = run([*_CLI, *command], keyless_env(), tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith("issued-token")
