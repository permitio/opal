import hashlib
from typing import Optional

from fastapi import APIRouter, Depends, Request
from limits import parse_many
from opal_common.authentication.deps import JWTAuthenticator, get_token_from_header
from opal_common.logger import logger
from opal_common.start_refusal import refuse_to_start
from slowapi import Limiter

SHARED_LIMIT_SETTING = "OPAL_CLIENT_LOAD_LIMIT_NOTATION"
PER_TOKEN_LIMIT_SETTING = "OPAL_CLIENT_LOAD_LIMIT_PER_TOKEN_NOTATION"


def _one_budget() -> str:
    return "global"


def _hash_of_token(request: Request) -> str:
    """The per-token limit's key: a hash of the signed part of the caller's
    bearer token (its header and claims), so the limiter never holds or logs
    the token itself.

    The signature is left out because the verifier accepts it with and
    without base64 padding: the same token in either spelling is one
    caller. The route's authenticator has already answered 401 to a
    request without a valid token, so every request that gets here has
    one.
    """
    token = get_token_from_header(request.headers.get("Authorization"))
    signed_part = token.rpartition(".")[0]
    return hashlib.sha256(signed_part.encode()).hexdigest()


def _check_notation(setting: str, notation: str) -> None:
    """Stops the start on a notation the limiter cannot read, which slowapi
    would only log, leaving the route without that limit.

    Raises:
        StartRefused: names the setting and the notation; an ERROR says
            it first.
    """
    try:
        parse_many(notation)
    except ValueError as e:
        refuse_to_start(
            f"Cannot start: {setting}={notation!r} is not a rate limit in `limits` "
            f"notation (e.g. '10 per second'): {e}"
        )


def init_loadlimit_router(
    loadlimit_notation: Optional[str],
    authenticator: JWTAuthenticator,
    per_token_notation: Optional[str] = None,
) -> APIRouter:
    """Initializes ``GET /loadlimit``, which opal-client with
    ``OPAL_WAIT_ON_SERVER_LOAD`` asks until it answers 200 before it connects.

    With ``loadlimit_notation`` (``OPAL_CLIENT_LOAD_LIMIT_NOTATION``) the route
    is rate limited across all callers of the worker, and answers 429 past
    the limit; without it the route always answers 200. Only this route is
    limited: ``/ws`` is not, so the limit spreads out the connections of the
    clients that wait on the route, not others.

    With authentication on, ``authenticator`` answers 401 to a request
    without a valid token before the limiter counts it, so only token holders
    can use up the limit. The shared limit is one budget for all of them: a
    fleet often shares one token or one proxy address, so no share per caller
    is set by default. ``per_token_notation``
    (``OPAL_CLIENT_LOAD_LIMIT_PER_TOKEN_NOTATION``) adds a limit per token,
    checked first: a request over it answers 429 and is not counted by the
    shared limit. With authentication off there is no token to tell callers
    apart, and it has no effect.

    Raises:
        ValueError: a notation the limiter cannot read; the message names
            its setting.
    """
    if loadlimit_notation:
        _check_notation(SHARED_LIMIT_SETTING, loadlimit_notation)
    if per_token_notation:
        _check_notation(PER_TOKEN_LIMIT_SETTING, per_token_notation)

    # FastAPI solves a route's dependencies before it calls the endpoint, and
    # the limiter counts inside the endpoint call: a 401 is never counted.
    router = APIRouter(dependencies=[Depends(authenticator)])
    limiter = Limiter(key_func=_one_budget)

    async def loadlimit(request: Request):
        return

    endpoint = loadlimit
    # One limiter for both limits: slowapi checks a route's limits in the order
    # they were added (the inner decorator first) and stops at the first that
    # refuses, so a request the per-token limit refuses never counts against
    # the shared one.
    if per_token_notation and authenticator.enabled:
        logger.info(f"GET /loadlimit is rate limited per token: {per_token_notation}")
        endpoint = limiter.limit(per_token_notation, key_func=_hash_of_token)(endpoint)
    elif per_token_notation:
        logger.info(
            f"{PER_TOKEN_LIMIT_SETTING} has no effect: authentication is off, so "
            "GET /loadlimit has no token to tell callers apart"
        )

    if loadlimit_notation:
        logger.info(f"rate limiting is on, configured limit: {loadlimit_notation}")
        endpoint = limiter.limit(loadlimit_notation)(endpoint)
        if authenticator.enabled and not per_token_notation:
            logger.warning(
                f"GET /loadlimit has one rate limit ({SHARED_LIMIT_SETTING}) for all "
                "token holders: one caller can use it up and hold back the start of "
                "every other client that waits on the route. Set "
                f"{PER_TOKEN_LIMIT_SETTING} to cap what each token may use."
            )

    router.get("/loadlimit")(endpoint)
    return router
