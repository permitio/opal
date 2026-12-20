import hmac
from typing import Any, cast
from uuid import UUID

from fastapi import Header, status
from fastapi.exceptions import HTTPException
from fastapi.security.utils import get_authorization_scheme_param
from opal_common.authentication.types import JWTClaims  # noqa: TC002  # inspect.signature evaluates signatures at runtime
from opal_common.authentication.verifier import JWTVerifier, Unauthorized
from opal_common.logger import logger


def get_token_from_header(authorization_header: str | None) -> str | None:
    """Extracts a bearer token from an HTTP Authorization header.

    when provided bearer token via websocket, we cannot use the fastapi
    built-in: oauth2_scheme.
    """
    if authorization_header is None or authorization_header == "":
        return None

    scheme, token = get_authorization_scheme_param(authorization_header)
    if not token or scheme.lower() != "bearer":
        return None

    return token


def verified_claims(verifier: JWTVerifier, token: str | None) -> JWTClaims:
    """The claims of a valid ``token``; empty when verification is off.

    Raises:
        Unauthorized: ``token`` is None or not valid.
    """
    if not verifier.enabled:
        logger.debug("JWT verification disabled, cannot verify requests!")
        return {}
    if token is None:
        raise Unauthorized(description="access token was not provided")
    claims: JWTClaims = verifier.verify(token)
    subject = claims.get("sub", "")

    invalid = Unauthorized(description="invalid sub claim")
    if not subject:
        raise invalid
    try:
        _ = UUID(subject)
    except ValueError as err:
        raise invalid from err

    # returns the entire claims dict so we can do more checks on it if needed
    return claims or {}


def verify_logged_in(verifier: JWTVerifier, token: str | None) -> JWTClaims:
    """Forces bearer token authentication with valid JWT or throws 401."""
    try:
        return verified_claims(verifier, token)
    except (Unauthorized, HTTPException) as err:
        # err.details is sometimes string and sometimes dict (starlette declares a str)
        detail = cast("object", err.detail)
        details: dict[Any, Any] = {}
        if isinstance(detail, dict):
            details = detail.copy()
        elif isinstance(detail, str):
            details = {"msg": detail}
        else:
            details = {"msg": repr(detail)}

        # logs the error and reraises
        # A refused request: one line, no traceback.
        logger.error(  # noqa: TRY400
            "Authentication failed with {} due to error: {}", err.status_code, details
        )
        raise


class _JWTAuthenticator:
    def __init__(self, verifier: JWTVerifier) -> None:
        self._verifier = verifier

    @property
    def verifier(self) -> JWTVerifier:
        return self._verifier

    @property
    def enabled(self) -> bool:
        return self._verifier.enabled


class JWTAuthenticator(_JWTAuthenticator):
    """Bearer token authentication for http(s) api endpoints.

    throws 401 if a valid jwt is not provided.
    """

    def __call__(self, authorization: str | None = Header(None)) -> JWTClaims:
        """The claims of the request's bearer token; a 401 when it is not valid."""
        token = get_token_from_header(authorization)
        return verify_logged_in(self._verifier, token)


class WebsocketJWTAuthenticator(_JWTAuthenticator):
    """Bearer token authentication for websocket endpoints.

    with fastapi ws endpoint, we cannot throw http exceptions inside dependencies,
    because no matter the http status code, uvicorn will treat it as http 500.
    see: https://github.com/encode/uvicorn/blob/master/uvicorn/protocols/websockets/websockets_impl.py#L168

    Instead we return the claims or None to the endpoint, in order for it to gracefully
    close the connection in case authentication was unsuccessful.

    In this case uvicorn's hardcoded behavior suits us:
    - if websocket.accept() was called, http 200 will be sent
    - if websocket.close() was called instead, http 403 will be sent
    no other status code are supported.
    see: https://github.com/encode/uvicorn/blob/master/uvicorn/protocols/websockets/websockets_impl.py#L189-L207

    thus we return a the claims or None and the endpoint can use it to potentially call
    websocket.close()
    """

    def __call__(self, authorization: str | None = Header(None)) -> JWTClaims | None:
        """The claims of the request's bearer token, or None when it is not valid."""
        token = get_token_from_header(authorization)
        try:
            return verify_logged_in(self._verifier, token)
        except Unauthorized, HTTPException:
            return None


class StaticBearerAuthenticator:
    """Bearer token authentication for http(s) api endpoints.

    throws 401 if token does not match a preconfigured value, and 503
    for every request when no token is configured (None or empty).
    """

    def __init__(self, preconfigured_token: str | None) -> None:
        self._preconfigured_token = preconfigured_token

    def __call__(self, authorization: str | None = Header(None)) -> None:
        """Refuse a request whose bearer token is not the configured one."""
        if self._preconfigured_token is None or self._preconfigured_token == "":
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "error": "the server has no master token configured; "
                    "set OPAL_AUTH_MASTER_TOKEN to enable this endpoint"
                },
            )

        if authorization is None:
            raise Unauthorized(description="Authorization header is required!")

        token = get_token_from_header(authorization)
        if token is None or not hmac.compare_digest(
            token.encode("utf-8"), self._preconfigured_token.encode("utf-8")
        ):
            raise Unauthorized(description="unauthorized to access this endpoint!")
