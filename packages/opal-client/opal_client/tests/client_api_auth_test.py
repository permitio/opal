"""Authentication on the opal-client API.

opal-client verifies tokens on its API with OPAL_AUTH_PUBLIC_KEY. A set
key that cannot verify tokens of OPAL_AUTH_JWT_ALGORITHM stops the
client at startup; only an unset key, with OPAL_AUTH_DISABLED=true, runs
the API without authentication.

With a key, the routes that change the client's state or read its secrets
take only a listener token: /callbacks, /policy-store/config,
/opal-server/connectivity and the two forced-reload triggers,
POST /data-updater/trigger and POST /policy-updater/trigger.

The tests build the real OpalClient app.
"""

from datetime import timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi.testclient import TestClient
from opal_client.client import OpalClient
from opal_common.authentication.signer import JWTSigner
from opal_common.authentication.types import JWTAlgorithm
from opal_common.config import opal_common_config

if TYPE_CHECKING:
    from cryptography.hazmat.primitives.asymmetric.types import PublicKeyTypes

RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
EC_KEY = ec.generate_private_key(ec.SECP256R1())


def _opal_client(**kwargs: Any) -> OpalClient:
    return OpalClient(inline_opa_enabled=False, data_updater=False, policy_updater=False, **kwargs)  # ty: ignore[invalid-argument-type]  # False: no updater; client.py's annotation lacks it


def _use_key(
    monkeypatch: pytest.MonkeyPatch, public_key: PublicKeyTypes | None, algorithm: JWTAlgorithm
) -> None:
    """``public_key`` and ``algorithm``.

    Without a key, OPAL_AUTH_DISABLED as well, which a client without one needs to start.
    """
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", public_key)
    monkeypatch.setattr(opal_common_config, "AUTH_DISABLED", public_key is None)
    monkeypatch.setattr(opal_common_config, "AUTH_JWT_ALGORITHM", algorithm)


@pytest.mark.parametrize(
    ("public_key", "algorithm"),
    [
        (RSA_KEY.public_key(), JWTAlgorithm.ES256),
        (EC_KEY.public_key(), JWTAlgorithm.EdDSA),
        (EC_KEY.public_key(), JWTAlgorithm.RS256),
    ],
    ids=["RSA key, ES256", "EC key, EdDSA", "EC key, RS256"],
)
def test_a_key_that_cannot_verify_the_algorithm_stops_the_client(
    monkeypatch: pytest.MonkeyPatch, public_key: PublicKeyTypes, algorithm: JWTAlgorithm
) -> None:
    _use_key(monkeypatch, public_key, algorithm)

    with pytest.raises(ValueError, match=r"\(OPAL_AUTH_PUBLIC_KEY\) cannot verify"):
        _opal_client()


def test_with_a_matching_key_the_listener_routes_need_a_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_key(monkeypatch, RSA_KEY.public_key(), JWTAlgorithm.RS256)

    client = _opal_client()

    assert client.verifier.enabled
    api = TestClient(client.app)
    assert api.get("/callbacks").status_code == 401
    assert api.get("/policy-store/config").status_code == 401


class _RecordingUpdaters:
    """Stands in for the data and policy updaters behind the trigger routes."""

    def __init__(self) -> None:
        self.data_reloads = 0
        self.policy_reloads = 0

    async def get_base_policy_data(self, *_args: object, **_kwargs: object) -> None:
        self.data_reloads += 1

    async def trigger_update_policy(self, *_args: object, **_kwargs: object) -> None:
        self.policy_reloads += 1


TRIGGER_ROUTES = ["/data-updater/trigger", "/policy-updater/trigger"]


def _token(peer_type: str | None = None) -> str:
    signer = JWTSigner(
        private_key=RSA_KEY,
        public_key=RSA_KEY.public_key(),
        algorithm=JWTAlgorithm.RS256,
        audience=opal_common_config.AUTH_JWT_AUDIENCE,
        issuer=opal_common_config.AUTH_JWT_ISSUER,
    )
    claims: dict[str, str] = {} if peer_type is None else {"peer_type": peer_type}
    return signer.sign(uuid4(), timedelta(minutes=5), claims)


def _client_with_updaters(
    monkeypatch: pytest.MonkeyPatch, public_key: PublicKeyTypes | None
) -> tuple[TestClient, _RecordingUpdaters]:
    _use_key(monkeypatch, public_key, JWTAlgorithm.RS256)
    updaters = _RecordingUpdaters()
    client = OpalClient(
        inline_opa_enabled=False,
        data_updater=updaters,  # ty: ignore[invalid-argument-type]  # a stand-in for both updaters
        policy_updater=updaters,  # ty: ignore[invalid-argument-type]  # a stand-in for both updaters
    )
    return TestClient(client.app), updaters


def _reloads(updaters: _RecordingUpdaters) -> int:
    return updaters.data_reloads + updaters.policy_reloads


@pytest.mark.parametrize("route", TRIGGER_ROUTES)
@pytest.mark.parametrize(
    ("peer_type", "authorization"),
    [
        (None, None),
        ("client", "token"),
        ("datasource", "token"),
        (None, "token"),
        (None, "not-a-jwt"),
    ],
    ids=["no-token", "client", "datasource", "no-peer-type", "not-a-jwt"],
)
def test_with_a_key_the_trigger_routes_refuse_all_but_listener_tokens(
    monkeypatch: pytest.MonkeyPatch, route: str, peer_type: str | None, authorization: str | None
) -> None:
    api, updaters = _client_with_updaters(monkeypatch, RSA_KEY.public_key())
    headers: dict[str, str] = {}
    if authorization == "token":
        headers = {"Authorization": f"Bearer {_token(peer_type)}"}
    elif authorization is not None:
        headers = {"Authorization": f"Bearer {authorization}"}

    response = api.post(route, headers=headers)

    assert response.status_code == 401
    assert _reloads(updaters) == 0


@pytest.mark.parametrize("route", TRIGGER_ROUTES)
def test_with_a_key_a_listener_token_triggers_a_reload(
    monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    api, updaters = _client_with_updaters(monkeypatch, RSA_KEY.public_key())

    response = api.post(route, headers={"Authorization": f"Bearer {_token('listener')}"})

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert _reloads(updaters) == 1


@pytest.mark.parametrize("route", TRIGGER_ROUTES)
def test_without_a_key_the_trigger_routes_need_no_token(
    monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    api, updaters = _client_with_updaters(monkeypatch, None)

    response = api.post(route)

    assert response.status_code == 200
    assert _reloads(updaters) == 1


def test_the_trigger_routes_stay_mounted_at_their_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    """A PDP-shaped client that embeds opal-client replaces both routes by path.

    It stops if either is missing.
    """
    _use_key(monkeypatch, RSA_KEY.public_key(), JWTAlgorithm.RS256)
    paths = _opal_client().app.openapi()["paths"]

    for route in TRIGGER_ROUTES:
        assert list(paths[route]) == ["post"]
