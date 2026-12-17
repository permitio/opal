"""POST /token refuses custom claims that set the token's own claims, and caps its lifetime.

Custom claims may not set the token's own claims, and the token's lifetime
is capped. The server sets ``peer_type`` (from the request's ``type``), ``sub``,
``aud``, ``iss``, ``iat`` and ``exp`` itself. A request whose ``claims``
name any of those, or ``nbf`` or ``jti``, is refused with 400 instead of
issuing a token whose peer type, subject, audience or lifetime are not what
the request's own fields say. A ``ttl`` longer than
``OPAL_AUTH_MAX_TOKEN_TTL_SECONDS`` (ten years by default) is refused the
same way. The response reports the token's expiry as naive UTC (no offset),
as it always has on the wire: callers compare it with naive datetimes. It
comes from the UTC clock whatever the local time zone
(``local_time_off_utc``). The tests run the real OpalServer app.
"""

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import jwt
import pytest
from opal_server.config import opal_server_config
from opal_server.tests.scoped_topic_subscriptions_test import (
    AUDIENCE,
    ISSUER,
    PRIVATE_KEY,
)
from opal_server.tests.token_route_master_token_test import (
    MASTER_TOKEN,
    _bearer,
    _client,
)

if TYPE_CHECKING:
    from httpx2 import Response

RESERVED = ["peer_type", "sub", "aud", "iss", "exp", "iat", "nbf", "jti"]
TEN_YEARS = timedelta(days=3653)
TTL = timedelta(hours=1)


def _request_token(body: dict[str, Any]) -> Response:
    return _client(MASTER_TOKEN).post("/token", json=body, headers=_bearer(MASTER_TOKEN))


def _claims(token: str) -> dict[str, Any]:
    return jwt.decode(
        token,
        PRIVATE_KEY.public_key(),
        algorithms=["RS256"],
        audience=AUDIENCE,
        issuer=ISSUER,
    )


@pytest.mark.parametrize("key", RESERVED)
def test_a_custom_claim_may_not_set_a_reserved_claim(key: str) -> None:
    response = _request_token(
        {"type": "client", "claims": {key: "datasource", "allowed_scopes": ["a"]}}
    )

    assert response.status_code == 400
    assert "token" not in response.json()
    assert repr(key) in response.json()["detail"]["error"]


def test_a_refusal_names_every_reserved_claim_in_the_request() -> None:
    response = _request_token(
        {"type": "client", "claims": {"exp": 1, "peer_type": "datasource", "x": 1}}
    )

    assert response.status_code == 400
    error = response.json()["detail"]["error"]
    assert "['exp', 'peer_type']" in error
    assert "'x'" not in error


def test_custom_claims_that_are_not_reserved_are_issued() -> None:
    """What a backend that registers scopes asks for a PDP-shaped client's token."""
    response = _request_token(
        {
            "type": "client",
            "ttl": timedelta(days=3650).total_seconds(),
            "claims": {"pdp_client_id": "c1", "allowed_scopes": ["c1"]},
        }
    )

    assert response.status_code == 200
    claims = _claims(response.json()["token"])
    assert claims["peer_type"] == "client"
    assert claims["pdp_client_id"] == "c1"
    assert claims["allowed_scopes"] == ["c1"]
    assert claims["exp"] - claims["iat"] == pytest.approx(
        timedelta(days=3650).total_seconds(), abs=2
    )


@pytest.mark.parametrize("ttl", [TEN_YEARS + timedelta(seconds=1), timedelta(days=36500), 1e12])
def test_a_ttl_over_the_limit_is_refused(ttl: timedelta | float) -> None:
    seconds = ttl.total_seconds() if isinstance(ttl, timedelta) else ttl
    response = _request_token({"type": "datasource", "ttl": seconds})

    assert response.status_code == 400
    assert "token" not in response.json()
    assert "OPAL_AUTH_MAX_TOKEN_TTL_SECONDS" in response.json()["detail"]["error"]


def test_a_ttl_of_the_limit_is_issued() -> None:
    response = _request_token({"type": "datasource", "ttl": TEN_YEARS.total_seconds()})

    assert response.status_code == 200


def test_the_limit_comes_from_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "AUTH_MAX_TOKEN_TTL_SECONDS", 3600)

    assert _request_token({"type": "client", "ttl": 3600}).status_code == 200
    assert _request_token({"type": "client", "ttl": 3601}).status_code == 400
    # The default ttl (365 days) is over this limit too.
    assert _request_token({"type": "client"}).status_code == 400


def test_zero_sets_no_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "AUTH_MAX_TOKEN_TTL_SECONDS", 0)

    response = _request_token({"type": "client", "ttl": timedelta(days=36500).total_seconds()})

    assert response.status_code == 200


def _utc_now_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


@pytest.mark.usefixtures("local_time_off_utc")
def test_the_reported_expiry_is_naive_utc_ttl_from_now() -> None:
    before = _utc_now_naive()
    response = _request_token({"id": str(uuid4()), "type": "client", "ttl": TTL.total_seconds()})
    after = _utc_now_naive()

    assert response.status_code == 200, response.text
    expired = datetime.fromisoformat(response.json()["details"]["expired"])
    assert expired.tzinfo is None
    assert before + TTL <= expired <= after + TTL
