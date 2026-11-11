from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, status
from opal_common.authentication.deps import StaticBearerAuthenticator
from opal_common.authentication.signer import JWTSigner
from opal_common.logger import logger
from opal_common.schemas.security import AccessToken, AccessTokenRequest, TokenDetails
from opal_server.config import opal_server_config

# The claims the server sets on a token itself; a request's custom claims may
# not set them, nor the registered claims nbf and jti.
RESERVED_CLAIMS = ("peer_type", "sub", "aud", "iss", "exp", "iat", "nbf", "jti")


def _refuse_bad_request(req: AccessTokenRequest) -> None:
    """Refuse a token request whose custom claims name a reserved claim, or
    whose ttl is longer than ``AUTH_MAX_TOKEN_TTL_SECONDS``.

    Raises:
        HTTPException: 400, naming what to change.
    """
    reserved = sorted(key for key in req.claims if key in RESERVED_CLAIMS)
    if reserved:
        logger.warning(
            "Refused POST /token: its custom claims set reserved claims {reserved}",
            reserved=reserved,
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": f"Custom claims may not set the reserved claims {reserved}: "
                "the server sets peer_type (from 'type'), sub (from 'id'), aud, "
                "iss, iat and exp (from 'ttl') itself"
            },
        )
    max_seconds = opal_server_config.AUTH_MAX_TOKEN_TTL_SECONDS
    if max_seconds > 0 and req.ttl > timedelta(seconds=max_seconds):
        logger.warning(
            "Refused POST /token: its ttl of {ttl} s is longer than {max_seconds} s "
            "(OPAL_AUTH_MAX_TOKEN_TTL_SECONDS)",
            ttl=req.ttl.total_seconds(),
            max_seconds=max_seconds,
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": f"ttl may be at most {max_seconds} seconds "
                "(OPAL_AUTH_MAX_TOKEN_TTL_SECONDS)"
            },
        )


def init_security_router(signer: JWTSigner, authenticator: StaticBearerAuthenticator):
    router = APIRouter()

    @router.post(
        "/token",
        status_code=status.HTTP_200_OK,
        response_model=AccessToken,
        dependencies=[Depends(authenticator)],
    )
    async def generate_new_access_token(req: AccessTokenRequest):
        if not signer.enabled:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="opal server was not configured with security, cannot generate tokens!",
            )

        _refuse_bad_request(req)
        claims = {"peer_type": req.type.value, **req.claims}
        jti = uuid4().hex
        token = signer.sign(
            sub=req.id, token_lifetime=req.ttl, custom_claims=claims, jti=jti
        )
        # The details report the token's own id with its claims, so that
        # OPAL_AUTH_REVOKED_TOKEN_IDS can name it.
        claims["jti"] = jti
        logger.info(f"Generated opal token: peer_type={req.type.value}")
        return AccessToken(
            token=token,
            details=TokenDetails(
                id=req.id,
                type=req.type,
                # Naive UTC, as it has always been on the wire: callers compare
                # it with naive datetimes.
                expired=datetime.now(timezone.utc).replace(tzinfo=None) + req.ttl,
                claims=claims,
            ),
        )

    return router
