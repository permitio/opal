"""opal-client refuses to start without a public key, unless authentication is off on purpose.

Without ``OPAL_AUTH_PUBLIC_KEY`` the client's API (the update triggers,
``/callbacks``, ``/policy-store/config``) would take requests without a
token. The client stops at startup instead, with an error naming both ways
out: set the OPAL server's public key, or set ``OPAL_AUTH_DISABLED=true`` for
local use. ``OPAL_AUTH_DISABLED=true`` with a public key set is a
contradiction, and stops it too. With the opt-out and no key it starts as
before, with its WARNING that its API's authentication is off. A client given
a verifier of its own is not checked.

Only running the client refuses: ``opal-client run`` stops before it starts
an engine, and a client that gunicorn or uvicorn starts stops with the error
in its log, with the default ``OPAL_LOG_MODULE_EXCLUDE_LIST``: one ERROR line,
no Traceback, and exit code 3, which both engines take as a start that cannot
succeed. A public key that cannot verify tokens signed with
``OPAL_AUTH_JWT_ALGORITHM`` stops it the same ways, and so do further keys
in ``OPAL_AUTH_VERIFICATION_KEYS`` it cannot use. The client's verifier takes
those keys and ``OPAL_AUTH_SIGNING_KID`` from its settings.

The client also refuses ``OPAL_POLICY_STORE_AUTH_TYPE=tls`` with
``OPAL_POLICY_STORE_TYPE=CEDAR``: cedar-agent takes no client certificate, so
the client would reach it with no credentials at all. It stops before it
starts the inline Cedar agent, with an error naming both settings and the
ways that work. Cedar with token authentication, or none, starts as before.
"""

import base64
import json
import re
import time
from pathlib import Path
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import get_default_algorithms
from opal_client import client as client_module
from opal_client.client import OpalClient
from opal_client.config import opal_client_config
from opal_client.policy_store.schemas import PolicyStoreAuth, PolicyStoreTypes
from opal_common.authentication.types import JWTAlgorithm
from opal_common.authentication.verifier import JWTVerifier, Unauthorized
from opal_common.config import opal_common_config
from opal_common.start_refusal import StartRefusedError
from opal_common.tests.keyless_start import (
    error_lines,
    first_answer,
    free_port,
    keyless_env,
    run,
)
from opal_common.tests.log_capture import capture_records

RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_NO_KEY = "Cannot start: OPAL_AUTH_PUBLIC_KEY is not set"
_CONTRADICTION = "Cannot start: OPAL_AUTH_DISABLED=true turns authentication off"
_CANNOT_VERIFY_ES256 = (
    "The public key (OPAL_AUTH_PUBLIC_KEY) cannot verify tokens signed with ES256"
)
_CEDAR_TLS = "OPAL_POLICY_STORE_AUTH_TYPE=tls does not work with OPAL_POLICY_STORE_TYPE=CEDAR"
_TLS_FILES = (
    "POLICY_STORE_TLS_CLIENT_CERT",
    "POLICY_STORE_TLS_CLIENT_KEY",
    "POLICY_STORE_TLS_CA",
)
_CLI = ["-c", "from opal_client.cli import cli; cli()"]
# No inline engine to start, and no server to connect to: the client needs
# neither to start.
_STANDALONE = {
    "OPAL_INLINE_OPA_ENABLED": "false",
    "OPAL_DATA_UPDATER_ENABLED": "false",
    "OPAL_POLICY_UPDATER_ENABLED": "false",
}
#: A further public key, in OPAL_AUTH_VERIFICATION_KEYS with kid ``b``.
FURTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_SYMMETRIC_SECRET = base64.urlsafe_b64encode(b"0" * 32).rstrip(b"=").decode()
_SYMMETRIC_KEYS = json.dumps(
    {"keys": [{"kty": "oct", "k": _SYMMETRIC_SECRET, "kid": "s", "alg": "HS256"}]}
)
_SYMMETRIC_REFUSAL = "OPAL_AUTH_VERIFICATION_KEYS: key 's' is a symmetric key"


@pytest.fixture(autouse=True)
def keep_log_sinks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_module, "configure_logs", lambda: None)


def _settings(monkeypatch: pytest.MonkeyPatch, *, with_key: bool, auth_disabled: bool) -> None:
    monkeypatch.setattr(
        opal_common_config,
        "AUTH_PUBLIC_KEY",
        RSA_KEY.public_key() if with_key else None,
    )
    monkeypatch.setattr(opal_common_config, "AUTH_JWT_ALGORITHM", JWTAlgorithm.RS256)
    monkeypatch.setattr(opal_common_config, "AUTH_DISABLED", auth_disabled)


def _client(**kwargs: Any) -> OpalClient:
    return OpalClient(inline_opa_enabled=False, data_updater=False, policy_updater=False, **kwargs)


def test_without_a_public_key_the_client_refuses_to_start(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch, with_key=False, auth_disabled=False)

    with capture_records() as logs, pytest.raises(ValueError, match=re.escape(_NO_KEY)) as refusal:
        _client()

    message = str(refusal.value)
    assert message.startswith(_NO_KEY)
    assert "the OPAL server's public key" in message
    assert "OPAL_AUTH_DISABLED=true" in message
    [logged] = [r for r in logs.deployed if r["message"] == message]
    assert logged["level"].name == "ERROR"


def test_auth_disabled_with_a_public_key_refuses_to_start(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch, with_key=True, auth_disabled=True)

    with (
        capture_records() as logs,
        pytest.raises(ValueError, match=re.escape(_CONTRADICTION)) as refusal,
    ):
        _client()

    message = str(refusal.value)
    assert message.startswith(_CONTRADICTION)
    assert "OPAL_AUTH_PUBLIC_KEY is set" in message
    [logged] = [r for r in logs.deployed if r["message"] == message]
    assert logged["level"].name == "ERROR"


def test_auth_disabled_without_a_key_starts_with_authentication_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _settings(monkeypatch, with_key=False, auth_disabled=True)

    with capture_records() as logs:
        client = _client()

    assert not client.verifier.enabled
    [warning] = [
        r
        for r in logs.deployed
        if r["message"].startswith("The client API's authentication is off")
    ]
    assert warning["level"].name == "WARNING"
    assert "OPAL_AUTH_PUBLIC_KEY" in warning["message"]


def test_a_verifier_passed_in_is_not_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch, with_key=False, auth_disabled=False)
    verifier = JWTVerifier(
        public_key=None,
        algorithm=JWTAlgorithm.RS256,
        audience=opal_common_config.AUTH_JWT_AUDIENCE,
        issuer=opal_common_config.AUTH_JWT_ISSUER,
    )

    assert not _client(verifier=verifier).verifier.enabled


def _key_set_settings(
    monkeypatch: pytest.MonkeyPatch, signing_kid: str | None, verification_keys: str | None
) -> None:
    monkeypatch.setattr(opal_common_config, "AUTH_SIGNING_KID", signing_kid)
    monkeypatch.setattr(opal_common_config, "AUTH_VERIFICATION_KEYS", verification_keys)


def _token(private_key: rsa.RSAPrivateKey, kid: str) -> str:
    claims = {
        "aud": opal_common_config.AUTH_JWT_AUDIENCE,
        "iss": opal_common_config.AUTH_JWT_ISSUER,
        "exp": int(time.time()) + 60,
    }
    return jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": kid})


def test_the_client_verifies_with_its_key_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch, with_key=True, auth_disabled=False)
    further = get_default_algorithms()["RS256"].to_jwk(FURTHER_KEY.public_key(), as_dict=True)
    keys = json.dumps({"keys": [{**further, "kid": "b", "alg": "RS256"}]})
    _key_set_settings(monkeypatch, "a", keys)
    verifier = _client().verifier

    assert verifier.verify(_token(RSA_KEY, "a"))
    assert verifier.verify(_token(FURTHER_KEY, "b"))
    with pytest.raises(Unauthorized):
        verifier.verify(_token(RSA_KEY, "z"))


def test_further_keys_it_cannot_use_stop_the_client_with_one_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The start check refuses, with one ERROR, before the verifier is built.

    The verifier's own refusal would be logged a second time where an engine starts the
    client (opal_client.main).
    """
    _settings(monkeypatch, with_key=True, auth_disabled=False)
    _key_set_settings(monkeypatch, None, _SYMMETRIC_KEYS)

    with capture_records() as logs, pytest.raises(StartRefusedError) as refused:
        _client()

    message = str(refused.value)
    assert message.startswith(_SYMMETRIC_REFUSAL)
    assert _SYMMETRIC_SECRET not in message
    [logged] = [r for r in logs.deployed if r["level"].name == "ERROR"]
    assert logged["message"] == message


def test_opal_client_run_without_keys_exits_with_the_error_on_stderr(tmp_path: Path) -> None:
    env = keyless_env(
        **_STANDALONE,
        OPAL_CLIENT_API_SERVER_HOST="127.0.0.1",
        OPAL_CLIENT_API_SERVER_PORT=str(free_port()),
    )

    result = run([*_CLI, "run"], env, tmp_path)

    assert result.returncode == 1, result.stderr
    assert _NO_KEY in result.stderr
    assert "OPAL_AUTH_DISABLED=true" in result.stderr
    assert "Traceback" not in result.stderr


def _rsa_public_key(directory: Path, algorithm: str) -> dict[str, str]:
    """RSA_KEY's public key, for tokens signed with ``algorithm``.

    It is written to a file in ``directory`` in the setting's default format (OpenSSH).
    """
    path = directory / "opal-auth-key.pub"
    path.write_bytes(
        RSA_KEY.public_key().public_bytes(
            serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
        )
    )
    return {"OPAL_AUTH_PUBLIC_KEY": str(path), "OPAL_AUTH_JWT_ALGORITHM": algorithm}


def test_opal_client_run_with_a_key_that_cannot_verify_the_algorithm_exits(tmp_path: Path) -> None:
    """Two API workers: the command ends at once with the key's refusal.

    Mutation: without the key check in ``run``, uvicorn starts the workers,
    each stops on the key, and uvicorn starts it again without end.
    """
    env = keyless_env(
        **_STANDALONE,
        **_rsa_public_key(tmp_path, "ES256"),
        OPAL_CLIENT_API_SERVER_WORKER_COUNT="2",
        OPAL_CLIENT_API_SERVER_HOST="127.0.0.1",
        OPAL_CLIENT_API_SERVER_PORT=str(free_port()),
    )

    result = run([*_CLI, "run"], env, tmp_path)

    assert result.returncode == 1, result.stderr
    assert _CANNOT_VERIFY_ES256 in result.stderr
    assert "Traceback" not in result.stderr
    assert "Starting OPAL client" not in result.stdout


def test_opal_client_run_with_further_keys_it_cannot_use_exits(tmp_path: Path) -> None:
    """A symmetric key in OPAL_AUTH_VERIFICATION_KEYS, with two API workers.

    The command ends at once with the refusal, which does not repeat the key.

    Mutation: without the key set in ``public_key_refusal``, ``run`` starts
    uvicorn, and ends only when its workers stop on the key set.
    """
    env = keyless_env(
        **_STANDALONE,
        **_rsa_public_key(tmp_path, "RS256"),
        OPAL_AUTH_VERIFICATION_KEYS=_SYMMETRIC_KEYS,
        OPAL_CLIENT_API_SERVER_WORKER_COUNT="2",
        OPAL_CLIENT_API_SERVER_HOST="127.0.0.1",
        OPAL_CLIENT_API_SERVER_PORT=str(free_port()),
    )

    result = run([*_CLI, "run"], env, tmp_path)

    assert result.returncode == 1, result.stderr
    assert _SYMMETRIC_REFUSAL in result.stderr
    assert _SYMMETRIC_SECRET not in result.stderr
    assert "Traceback" not in result.stderr
    assert "Starting OPAL client" not in result.stdout


@pytest.mark.parametrize(
    ("settings", "refusal", "exit_code"),
    [
        (
            {"OPAL_AUTH_REVOKED_TOKEN_IDS": "[1"},
            "Cannot start: OPAL_AUTH_REVOKED_TOKEN_IDS starts with '['",
            1,
        ),
        (
            {"OPAL_POLICY_STORE_TYPE": "CEDAR", "OPAL_POLICY_STORE_AUTH_TYPE": "tls"},
            _CEDAR_TLS,
            3,
        ),
    ],
    ids=["checked before the workers", "checked by the workers"],
)
@pytest.mark.parametrize("engine", ["uvicorn", "gunicorn"])
def test_opal_client_run_fails_when_two_workers_would_refuse_to_start(
    *, engine: str, settings: dict[str, str], refusal: str, exit_code: int, tmp_path: Path
) -> None:
    """Mutation: uvicorn.run returns once its workers stopped, and the command ends with 0."""
    env = keyless_env(
        **_STANDALONE,
        **_rsa_public_key(tmp_path, "RS256"),
        **settings,
        OPAL_CLIENT_API_SERVER_WORKER_COUNT="2",
        OPAL_CLIENT_API_SERVER_HOST="127.0.0.1",
        OPAL_CLIENT_API_SERVER_PORT=str(free_port()),
    )

    result = run([*_CLI, "run", "--engine-type", engine], env, tmp_path)

    assert result.returncode == exit_code, result.stderr
    assert refusal in result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize("engine", ["uvicorn", "gunicorn"])
def test_opal_client_run_gives_its_options_to_both_workers(engine: str, tmp_path: Path) -> None:
    """The options turn authentication on, and the store's TLS off, against the variables.

    uvicorn starts each of two workers as a new process, and gunicorn's import
    the client themselves: a route that needs a token refuses a request without
    one, and no log shows a secret option.

    Mutation: without the common settings' export in ``run``, the workers read
    the variable alone, and the route answers 200; without the client's, they
    refuse to start, as Cedar takes no client certificate.
    """
    port = free_port()
    options = {
        "--auth-disabled": "false",
        "--auth-public-key": _rsa_public_key(tmp_path, "RS256")["OPAL_AUTH_PUBLIC_KEY"],
        "--policy-store-auth-type": "none",
        "--client-token": "client-token-option",
        "--client-api-server-worker-count": "2",
        "--client-api-server-host": "127.0.0.1",
        "--client-api-server-port": str(port),
    }
    arguments = [text for option in options.items() for text in option]
    env = keyless_env(
        **_STANDALONE,
        OPAL_AUTH_DISABLED="true",
        OPAL_INLINE_CEDAR_ENABLED="false",
        OPAL_POLICY_STORE_TYPE="CEDAR",
        OPAL_POLICY_STORE_AUTH_TYPE="tls",
        # macOS ends a forked worker that asks the system for its proxies, as the client does.
        OBJC_DISABLE_INITIALIZE_FORK_SAFETY="YES",
    )

    status, stderr = first_answer(
        [*_CLI, *arguments, "run", "--engine-type", engine],
        env,
        tmp_path,
        f"http://127.0.0.1:{port}/policy-store/config",
    )

    assert status == 401, stderr
    assert "client-token-option" not in stderr


def test_uvicorn_with_two_workers_stops_on_a_key_that_cannot_verify(tmp_path: Path) -> None:
    """The app started with ``uvicorn --workers 2`` directly.

    No check of ``opal-client run`` guards it: each worker logs the refusal once and exits
    with status 3, which uvicorn's supervisor takes as a failed start, so it stops instead
    of starting the worker again.

    Mutation: without the exit in opal_client.main, a worker ends with a
    Traceback and status 1, and uvicorn starts it again without end.
    """
    env = keyless_env(**_STANDALONE, **_rsa_public_key(tmp_path, "ES256"))
    engine = ["-m", "uvicorn", "opal_client.main:app", "--workers", "2"]

    result = run([*engine, "--port", str(free_port())], env, tmp_path)

    refusals = [line for line in error_lines(result.stderr) if _CANNOT_VERIFY_ES256 in line]
    assert 1 <= len(refusals) <= 2, result.stderr
    assert "failed to start, stopping the parent process" in result.stderr
    assert "Traceback" not in result.stderr


def test_under_uvicorn_the_error_is_in_the_log_on_stderr(tmp_path: Path) -> None:
    """Gunicorn's master refuses before it starts the client (gunicorn_master_refusal_test.py).

    Mutation: without the exit in opal_client.main, uvicorn ends with a
    Traceback and exit code 1; logging the refusal there again puts it in the
    log twice.
    """
    uvicorn = ["-m", "uvicorn", "opal_client.main:app", "--port", str(free_port())]

    result = run(uvicorn, keyless_env(**_STANDALONE), tmp_path)

    assert result.returncode == 3, result.stderr
    refusals = [line for line in error_lines(result.stderr) if _NO_KEY in line]
    assert len(refusals) == 1, result.stderr
    assert "Traceback" not in result.stderr


def test_under_uvicorn_a_key_for_its_algorithm_starts_the_client(tmp_path: Path) -> None:
    """RSA_KEY's public key for RS256, with two workers.

    The client's API answers ``GET /healthcheck`` (503, with no policy store beside it), and
    its log has no ERROR. (Not under gunicorn: on macOS its forked workers of the client can
    abort on Objective-C's fork-safety check before they answer.).

    Mutation: a key check that refuses a key able to verify the algorithm,
    or an exit in opal_client.main on a start nothing refused, ends the
    client before it answers.
    """
    port = free_port()
    uvicorn = ["-m", "uvicorn", "opal_client.main:app", "--workers", "2"]
    env = keyless_env(**_STANDALONE, **_rsa_public_key(tmp_path, "RS256"))

    status, stderr = first_answer(
        [*uvicorn, "--port", str(port)],
        env,
        tmp_path,
        f"http://127.0.0.1:{port}/healthcheck",
    )

    assert status is not None, stderr
    assert error_lines(stderr) == [], stderr


@pytest.mark.parametrize(
    "command",
    [["print-config"], ["generate-secret"], ["run", "--help"]],
    ids=" ".join,
)
def test_other_commands_work_without_keys(command: list[str], tmp_path: Path) -> None:
    result = run([*_CLI, *command], keyless_env(), tmp_path)

    assert result.returncode == 0, result.stderr
    assert "Cannot start" not in result.stderr


def _cedar_store(monkeypatch: pytest.MonkeyPatch, auth_type: PolicyStoreAuth) -> None:
    """Cedar as the policy store, with the inline agent on (the default).

    It has a store token, and the TLS files an OPA setup would have.
    """
    monkeypatch.setattr(opal_client_config, "POLICY_STORE_TYPE", PolicyStoreTypes.CEDAR)
    monkeypatch.setattr(opal_client_config, "INLINE_CEDAR_ENABLED", True)
    monkeypatch.setattr(opal_client_config, "POLICY_STORE_AUTH_TYPE", auth_type)
    monkeypatch.setattr(opal_client_config, "POLICY_STORE_AUTH_TOKEN", "store-token")
    for setting in _TLS_FILES:
        monkeypatch.setattr(opal_client_config, setting, f"/certs/{setting.lower()}.pem")


def test_tls_policy_store_auth_with_cedar_refuses_to_start(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch, with_key=True, auth_disabled=False)
    _cedar_store(monkeypatch, PolicyStoreAuth.TLS)

    with (
        capture_records() as logs,
        pytest.raises(ValueError, match=re.escape(_CEDAR_TLS)) as refusal,
    ):
        _client()

    message = str(refusal.value)
    assert message.startswith(_CEDAR_TLS)
    assert "OPAL_POLICY_STORE_AUTH_TYPE to token" in message
    assert "OPAL_POLICY_STORE_AUTH_TOKEN" in message
    [logged] = [r for r in logs.deployed if r["message"] == message]
    assert logged["level"].name == "ERROR"


@pytest.mark.parametrize("auth_type", [PolicyStoreAuth.NONE, PolicyStoreAuth.TOKEN])
def test_cedar_with_token_or_no_policy_store_auth_starts(
    monkeypatch: pytest.MonkeyPatch, auth_type: PolicyStoreAuth
) -> None:
    _settings(monkeypatch, with_key=True, auth_disabled=False)
    _cedar_store(monkeypatch, auth_type)

    client = _client()

    assert client.policy_store_type == PolicyStoreTypes.CEDAR
    assert client.engine_runner


def test_under_uvicorn_tls_with_cedar_stops_the_client_with_the_error(tmp_path: Path) -> None:
    env = keyless_env(
        **_STANDALONE,
        OPAL_AUTH_DISABLED="true",
        OPAL_POLICY_STORE_TYPE="CEDAR",
        OPAL_POLICY_STORE_AUTH_TYPE="tls",
    )
    uvicorn = ["-m", "uvicorn", "opal_client.main:app", "--port", str(free_port())]

    result = run(uvicorn, env, tmp_path)

    assert result.returncode == 3, result.stderr
    refusals = [line for line in error_lines(result.stderr) if _CEDAR_TLS in line]
    assert len(refusals) == 1, result.stderr
    assert "Traceback" not in result.stderr
