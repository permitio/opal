from fastapi import FastAPI, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from opal_common.config import opal_common_config
from opal_common.logger import logger
from pydantic import BaseModel

# Keys pydantic v2 adds to each validation error that we must not echo back:
# ``input`` carries the offending value verbatim (and, unlike ``str(exc)``, is
# not truncated), ``ctx`` can embed it too, and ``url`` is just a docs link.
_UNSAFE_ERROR_KEYS = frozenset({"input", "ctx", "url"})


class ErrorResponse(BaseModel):
    """The body of a response to an uncaught server exception."""

    error: str


def _allow_credentials() -> bool:
    """Whether CORS allows credentials.

    Only when ``ALLOWED_ORIGINS`` names the origins, not with ``*``.

    With ``*`` and credentials allowed, Starlette answers a credentialed
    call from any site with that site's origin and allows its credentials.
    """
    return "*" not in opal_common_config.ALLOWED_ORIGINS


def get_response() -> JSONResponse:
    """The JSON 500 response to an uncaught server exception."""
    error = ErrorResponse(error="Uncaught server exception")
    json_error = jsonable_encoder(error.model_dump())
    return JSONResponse(content=json_error, status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)


def register_default_server_exception_handler(app: FastAPI) -> None:
    """Registers a default exception handler for HTTP 500 exceptions.

    Since fastapi does not include CORS headers by default in 500
    exceptions, we need to include them manually. Otherwise the frontend
    cries on the wrong issue.
    """

    @app.exception_handler(status.HTTP_500_INTERNAL_SERVER_ERROR)
    async def default_server_exception_handler(
        request: Request, exception: Exception
    ) -> JSONResponse:
        response = get_response()
        logger.opt(exception=exception).error("Uncaught server exception: {exc}", exc=exception)

        # Since the CORSMiddleware is not executed when an unhandled server exception
        # occurs, we need to manually set the CORS headers ourselves if we want the FE
        # to receive a proper JSON 500, opposed to a CORS error.
        # Setting CORS headers on server errors is a bit of a philosophical topic of
        # discussion in many frameworks, and it is currently not handled in FastAPI.
        # See dotnet core for a recent discussion, where ultimately it was
        # decided to return CORS headers on server failures:
        # https://github.com/dotnet/aspnetcore/issues/2378
        origin = request.headers.get("origin", "")

        if origin:
            # Have the middleware do the heavy lifting for us to parse
            # all the config, then update our response headers
            cors = CORSMiddleware(
                app=app,
                allow_origins=opal_common_config.ALLOWED_ORIGINS,
                allow_credentials=_allow_credentials(),
                allow_methods=["*"],
                allow_headers=["*"],
            )

            # Logic directly from Starlette's CORSMiddleware:
            # https://github.com/encode/starlette/blob/master/starlette/middleware/cors.py#L152

            response.headers.update(cors.simple_headers)
            has_cookie = "cookie" in request.headers

            # If request includes any cookie headers and credentials are
            # allowed, then we must respond with the specific origin instead
            # of '*'.
            if cors.allow_all_origins and cors.allow_credentials and has_cookie:
                response.headers["Access-Control-Allow-Origin"] = origin

            # If we only allow specific origins, then we have to mirror back
            # the Origin header in the response.
            elif not cors.allow_all_origins and cors.is_allowed_origin(origin=origin):
                response.headers["Access-Control-Allow-Origin"] = origin
                response.headers.add_vary_header("Origin")

        return response


def register_request_validation_exception_handler(app: FastAPI) -> None:
    """Strips the rejected input out of 422 validation responses.

    From pydantic v2 each error object carries an ``input`` key holding the
    value that failed validation, and FastAPI's default handler serializes
    ``exc.errors()`` wholesale. On routes that accept credential-bearing bodies
    (``/data/config``, ``/data/callback_report``, ``/scopes``, ``/callbacks``)
    that echoes fetcher ``Authorization`` headers and git deploy keys straight
    back to the caller - and into whatever proxy logs, APM traces and error
    trackers sit in front of them. It also routes around ``RedactedReprMixin``,
    since pydantic-core builds the error from the raw input and never consults
    the model's repr.

    Note ``ConfigDict(hide_input_in_errors=True)`` only cleans the *string*
    form, and ``exc.errors(include_input=False)`` raises ``TypeError`` -
    FastAPI's ``RequestValidationError.errors()`` takes no keyword arguments.
    """

    @app.exception_handler(RequestValidationError)
    async def request_validation_exception_handler(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        sanitized = [
            {k: v for k, v in error.items() if k not in _UNSAFE_ERROR_KEYS}
            for error in exc.errors()
        ]
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content=jsonable_encoder({"detail": sanitized}),
        )


def configure_cors_middleware(app: FastAPI) -> None:
    """Add CORS middleware for ``ALLOWED_ORIGINS`` to the app."""
    app.add_middleware(
        CORSMiddleware,
        allow_origins=opal_common_config.ALLOWED_ORIGINS,
        allow_credentials=_allow_credentials(),
        allow_methods=["*"],
        allow_headers=["*"],
    )


def configure_middleware(app: FastAPI) -> None:
    """Register OPAL's exception handlers and CORS middleware on the app."""
    register_default_server_exception_handler(app)
    register_request_validation_exception_handler(app)
    configure_cors_middleware(app)
