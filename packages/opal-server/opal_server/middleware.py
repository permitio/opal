from typing import Optional

from fastapi import FastAPI, status
from fastapi.responses import JSONResponse
from opal_common.logger import logger
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send


class _BodyTooLarge(Exception):
    """Raised to the app when it reads a request body past the limit."""


def _declared_length(scope: Scope) -> Optional[int]:
    """The request's Content-Length, or None when it has none.

    Raises:
        ValueError: the header is not a number of bytes.
    """
    value = Headers(scope=scope).get("content-length")
    if value is None:
        return None
    if not (value.isascii() and value.isdigit()):
        raise ValueError(f"Content-Length {value!r} is not a number of bytes")
    # int() refuses a string of more than 4300 digits with a ValueError too.
    return int(value)


def _error(status_code: int, detail: str) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=status_code)


def _too_large() -> JSONResponse:
    return _error(status.HTTP_413_CONTENT_TOO_LARGE, "Request body too large")


class RequestBodyLimitMiddleware:
    """Refuses an HTTP request whose body is larger than ``max_body_bytes``.

    It runs before routing, so before a route's authentication and
    before anything reads or parses the body. When the Content-Length
    header is over the limit, the request gets 413 and the app never
    sees it; when that header is malformed, 400. The body is also
    counted as the app reads it, which is what limits a body sent
    without the header (chunked): once the count passes the limit the
    app's read fails, and the request gets 413, or is aborted if its
    response has already started. Websocket connections are not limited.
    """

    def __init__(self, app: ASGIApp, max_body_bytes: int) -> None:
        self.app = app
        self.max_body_bytes = max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        try:
            declared = _declared_length(scope)
        except ValueError:
            self._log_refusal(scope, "its Content-Length is not a number of bytes")
            response = _error(
                status.HTTP_400_BAD_REQUEST, "Invalid Content-Length header"
            )
            await response(scope, receive, send)
            return
        if declared is not None and declared > self.max_body_bytes:
            self._log_refusal(
                scope,
                f"its Content-Length, {declared} bytes, is over the limit of "
                f"{self.max_body_bytes} bytes (OPAL_MAX_REQUEST_BODY_BYTES)",
            )
            await _too_large()(scope, receive, send)
            return
        await self._call_counting(scope, receive, send)

    async def _call_counting(self, scope: Scope, receive: Receive, send: Send) -> None:
        received = 0
        too_large = False
        response_started = False

        async def counting_receive() -> Message:
            nonlocal received, too_large
            if too_large:
                raise _BodyTooLarge()
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_body_bytes:
                    too_large = True
                    self._log_refusal(
                        scope,
                        f"its body passed the limit of {self.max_body_bytes} bytes "
                        f"(OPAL_MAX_REQUEST_BODY_BYTES) at {received} bytes",
                    )
                    raise _BodyTooLarge()
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal response_started
            if too_large and not response_started:
                # The app's answer to a body it could not read whole; the
                # 413 below goes out instead.
                return
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, counting_receive, guarded_send)
        except _BodyTooLarge:
            if response_started:
                raise
        if too_large and not response_started:
            await _too_large()(scope, receive, send)

    @staticmethod
    def _log_refusal(scope: Scope, reason: str) -> None:
        logger.warning(
            "Refused {method} {path}: {reason}",
            method=scope["method"],
            path=scope["path"],
            reason=reason,
        )


def configure_request_body_limit(app: FastAPI, max_body_bytes: int) -> None:
    """Applies ``RequestBodyLimitMiddleware`` to ``app``; 0 sets no limit.

    Raises:
        ValueError: ``max_body_bytes`` is negative.
    """
    if max_body_bytes < 0:
        raise ValueError(
            f"OPAL_MAX_REQUEST_BODY_BYTES is {max_body_bytes}: set it to the "
            "largest request body the server accepts, in bytes, or 0 for no limit"
        )
    if max_body_bytes:
        app.add_middleware(RequestBodyLimitMiddleware, max_body_bytes=max_body_bytes)
