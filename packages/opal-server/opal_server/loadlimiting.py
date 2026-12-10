from typing import Optional

from fastapi import APIRouter, Depends, Request
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.logger import logger
from slowapi import Limiter


def init_loadlimit_router(
    loadlimit_notation: Optional[str], authenticator: JWTAuthenticator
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
    can use up the limit. The limit stays one budget for all of them: a fleet
    often shares one token or one proxy address, so a share per caller would
    cut it down.
    """
    # FastAPI solves a route's dependencies before it calls the endpoint, and
    # the limiter counts inside the endpoint call: a 401 is never counted.
    router = APIRouter(dependencies=[Depends(authenticator)])

    # We want to globally limit the endpoint, not per client
    limiter = Limiter(key_func=lambda: "global")

    if loadlimit_notation:
        logger.info(f"rate limiting is on, configured limit: {loadlimit_notation}")

        @router.get("/loadlimit")
        @limiter.limit(loadlimit_notation)
        async def loadlimit(request: Request):
            return

    else:

        @router.get("/loadlimit")
        async def loadlimit(request: Request):
            return

    return router
