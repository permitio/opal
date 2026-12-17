"""No route may echo a rejected request body back to the caller.

`opal_common.middleware.register_request_validation_exception_handler` strips
the rejected `input` out of 422 responses. That fix was written against the five
routes a review named; this sweeps **every body-accepting route on both the
server and the client app**, discovered from each app's own OpenAPI spec rather
than listed by hand, so a route added later is covered without anyone
remembering to add it here.

Why it matters: from pydantic v2 each validation error carries the offending
value, and FastAPI serializes `exc.errors()` wholesale. On a credential-bearing
body that puts a live secret into the 422 - and into every proxy log, APM trace
and error tracker in front of it. It also bypasses `RedactedReprMixin`, because
pydantic-core builds the error from the raw input and never consults the repr.
"""

from typing import TYPE_CHECKING, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opal_client.client import OpalClient
from opal_server.config import opal_server_config
from opal_server.server import OpalServer
from pydantic import BaseModel

if TYPE_CHECKING:
    from opal_client.data.updater import DataUpdater
    from opal_client.policy.updater import PolicyUpdater

# A value that must never come back. Distinctive enough that a substring match
# cannot be a coincidence.
CANARY = "opal-canary-b6f2c1a9-DO-NOT-ECHO"
CANARY_KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\\n" + CANARY + "\\n"

# Keys a credential plausibly arrives under. Each malformed body seeds all of
# them, so a route that echoes ANY part of its input trips the assertion.
SECRET_SHAPED = {
    "Authorization": f"Bearer {CANARY}",
    "private_key": CANARY_KEY,
    "token": CANARY,
    "password": CANARY,
    "api_key": CANARY,
}

# POST /token answers 503 before it reads its body when the server has no
# master token, and 401 to a request without it: the sweep gives the server
# one and sends it, so that /token's body is validated like every other
# route's. The routes that check a JWT do not verify it here (the server has
# no keys), so the header changes nothing for them.
MASTER_TOKEN = "sweep-master-token"
HEADERS = {"Authorization": f"Bearer {MASTER_TOKEN}"}

# OpalClient keeps an updater it is given, so a falsy one leaves that updater out.
_NO_UPDATER: object = False


def _server_app() -> FastAPI:
    # scopes routes are gated on this; enable so the sweep sees the full surface
    saved = opal_server_config.SCOPES
    opal_server_config.SCOPES = True
    try:
        return OpalServer(
            init_policy_watcher=False,
            broadcaster_uri=None,
            enable_jwks_endpoint=False,
            master_token=MASTER_TOKEN,
        ).app
    finally:
        opal_server_config.SCOPES = saved


def _client_app() -> FastAPI:
    """The opal-CLIENT app.

    Swept too, because `POST /callbacks` lives here and is the one client route
    that accepts a credential-bearing body. It is protected today only because
    the handler is registered in `configure_middleware`, which both apps call -
    i.e. by construction, not by any assertion. Moving that registration into
    the server alone leaves the client echoing whole tokens while every other
    test stays green, which is exactly the regression this covers.
    """
    return OpalClient(
        inline_opa_enabled=False,
        data_updater=cast("DataUpdater", _NO_UPDATER),
        policy_updater=cast("PolicyUpdater", _NO_UPDATER),
    ).app


APPS = {"server": _server_app(), "client": _client_app()}
CLIENTS = {name: TestClient(app, raise_server_exceptions=False) for name, app in APPS.items()}


def _body_routes() -> list[tuple[str, str, str]]:
    """(app, method, path) for every operation declaring a request body."""
    out: list[tuple[str, str, str]] = []
    for app_name, app in APPS.items():
        for path, ops in app.openapi().get("paths", {}).items():
            for method, op in ops.items():
                if method.upper() in {"POST", "PUT", "PATCH"} and "requestBody" in op:
                    out.append((app_name, method.upper(), path))
    return sorted(out)


BODY_ROUTES = _body_routes()


def _concrete(path: str) -> str:
    """Fill path params with a harmless literal."""
    out = ["canary-scope" if part.startswith("{") else part for part in path.split("/")]
    return "/".join(out)


# Malformed bodies, each carrying the canary somewhere. The point is not to be
# valid for any particular route - it is to be REJECTED while containing a
# secret, which is exactly when the echo happened.
MALFORMED_BODIES = {
    "flat_secrets": dict(SECRET_SHAPED),
    "nested_config": {"config": {"headers": dict(SECRET_SHAPED)}},
    "entries_missing_url": {
        "entries": [{"config": {"headers": dict(SECRET_SHAPED)}}],
        "reason": CANARY,
        # Every field of POST /token's body has a default; a ttl that is not
        # a duration is what makes it invalid.
        "ttl": CANARY,
    },
    "bad_auth_discriminator": {
        "policy": {"auth": dict(SECRET_SHAPED, auth_type="not-a-real-type")}
    },
    "wrong_type_for_object": [dict(SECRET_SHAPED)],
    "wrong_type_scalar": CANARY,
}


@pytest.mark.parametrize(("app_name", "method", "path"), BODY_ROUTES, ids=str)
@pytest.mark.parametrize("shape", sorted(MALFORMED_BODIES))
def test_route_never_echoes_the_rejected_body(
    app_name: str, method: str, path: str, shape: str
) -> None:
    response = CLIENTS[app_name].request(
        method, _concrete(path), json=MALFORMED_BODIES[shape], headers=HEADERS
    )

    body = response.text
    assert CANARY not in body, (
        f"\n[{app_name}] {method} {path} echoed the rejected input back.\n"
        f"  malformed body shape: {shape}\n"
        f"  status: {response.status_code}\n"
        f"  response: {body[:400]}\n\n"
        "A 422 must carry only loc/msg/type - see "
        "opal_common.middleware.register_request_validation_exception_handler."
    )


@pytest.mark.parametrize(("app_name", "method", "path"), BODY_ROUTES, ids=str)
def test_route_still_reports_useful_validation_errors(
    app_name: str, method: str, path: str
) -> None:
    """Stripping `input` must not strip the diagnostics with it."""
    response = CLIENTS[app_name].request(
        method,
        _concrete(path),
        json=MALFORMED_BODIES["entries_missing_url"],
        headers=HEADERS,
    )

    if response.status_code != 422:
        pytest.skip(f"[{app_name}] {method} {path} did not reach body validation")

    detail = response.json().get("detail")
    assert isinstance(detail, list), f"no error detail: {response.text[:200]}"
    assert detail, f"no error detail: {response.text[:200]}"
    for error in detail:
        assert {"loc", "msg", "type"} <= set(error), f"lost diagnostics: {error}"
        for unsafe in ("input", "ctx", "url"):
            assert unsafe not in error, f"{unsafe!r} survived in: {error}"


def test_the_token_route_reaches_body_validation() -> None:
    """POST /token is swept through body validation like every other route, not skipped.

    POST /token, whose body names the claims of a token, is swept through
    body validation like every other route, not skipped.
    """
    assert ("server", "POST", "/token") in BODY_ROUTES
    response = CLIENTS["server"].post(
        "/token", json=MALFORMED_BODIES["entries_missing_url"], headers=HEADERS
    )
    assert response.status_code == 422


def test_sweep_found_routes() -> None:
    """A sweep over an empty route list would pass for the wrong reason."""
    assert len(BODY_ROUTES) >= 6, (
        f"only {len(BODY_ROUTES)} body-accepting routes discovered - the OpenAPI "
        "sweep is broken and every assertion above is vacuous"
    )


def test_sweep_covers_both_apps() -> None:
    """The docstring promises both apps; assert it rather than trusting it.

    The client contributes exactly one body-accepting route, `POST
    /callbacks`, and it is the credential-bearing one. A sweep that
    silently covered only the server would still look healthy on count
    alone.
    """
    apps = {app for app, _, _ in BODY_ROUTES}
    assert apps == {"server", "client"}, f"swept only: {sorted(apps)}"
    assert ("client", "POST", "/callbacks") in BODY_ROUTES, (
        "the client's POST /callbacks is not in the sweep - it is the one client "
        f"route that accepts a credential-bearing body. Found: {BODY_ROUTES}"
    )


def test_canary_would_be_visible_without_the_handler() -> None:
    """Control: prove the canary is actually reachable in a 422 body.

    Without this, a canary that never appears even in the unsanitized case
    would make the whole sweep prove nothing.
    """

    class _Body(BaseModel):
        required_field: str

    unsanitized = FastAPI()

    @unsanitized.post("/probe", response_model=None)
    async def probe(body: _Body) -> dict[str, str]:  # pragma: no cover - never reached on 422
        del body
        return {}

    raw = TestClient(unsanitized, raise_server_exceptions=False).post(
        "/probe", json={"config": {"headers": dict(SECRET_SHAPED)}}
    )

    assert raw.status_code == 422
    assert CANARY in raw.text, (
        "the canary does not appear even in an UNSANITIZED 422, so the sweep "
        "above cannot detect a leak"
    )
