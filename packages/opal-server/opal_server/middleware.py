from typing import TYPE_CHECKING

from fastapi import FastAPI, status
from fastapi.responses import JSONResponse
from opal_common.logger import logger
from starlette.datastructures import Headers

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Message, Receive, Scope, Send


class _BodyTooLarge(Exception):  # noqa: N818  # request_body_limit_test imports this name
    """Raised to the app when it reads a request body past the limit."""


def _declared_length(scope: Scope) -> int | None:
    """Return the request's Content-Length, or None when it has none.

    Args:
        scope: The request's ASGI scope.

    Returns:
        The declared length in bytes, or None.

    Raises:
        ValueError: the header is not a number of bytes.
    """
    value = Headers(scope=scope).get("content-length")
    if value is None:
        return None
    if not (value.isascii() and value.isdigit()):
        msg = f"Content-Length {value!r} is not a number of bytes"
        raise ValueError(msg)
    # int() refuses a string of more than 4300 digits with a ValueError too.
    return int(value)


def _error(status_code: int, detail: str) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=status_code)


def _too_large() -> JSONResponse:
    return _error(status.HTTP_413_CONTENT_TOO_LARGE, "Request body too large")


def _log_refusal(scope: Scope, reason: str) -> None:
    logger.warning(
        "Refused {method} {path}: {reason}",
        method=scope["method"],
        path=scope["path"],
        reason=reason,
    )


class _CountingChannel:
    """The app's receive and send for one request, counting the body as the app reads it.

    Once the count passes ``max_body_bytes``, every read raises ``_BodyTooLarge``,
    and the app's answer is held back until its response has started.
    """

    def __init__(self, scope: Scope, receive: Receive, send: Send, max_body_bytes: int) -> None:
        self._scope = scope
        self._receive = receive
        self._send = send
        self._max_body_bytes = max_body_bytes
        self._received = 0
        self.too_large = False
        self.response_started = False

    async def receive(self) -> Message:
        if self.too_large:
            raise _BodyTooLarge
        message = await self._receive()
        if message["type"] == "http.request":
            self._received += len(message.get("body", b""))
            if self._received > self._max_body_bytes:
                self.too_large = True
                _log_refusal(
                    self._scope,
                    f"its body passed the limit of {self._max_body_bytes} bytes "
                    f"(OPAL_MAX_REQUEST_BODY_BYTES) at {self._received} bytes",
                )
                raise _BodyTooLarge
        return message

    async def send(self, message: Message) -> None:
        if self.too_large and not self.response_started:
            # The app's answer to a body it could not read whole; the
            # 413 goes out instead.
            return
        if message["type"] == "http.response.start":
            self.response_started = True
        await self._send(message)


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
        """Handle one ASGI connection, refusing an HTTP request whose body is too large.

        Args:
            scope: The connection's ASGI scope.
            receive: Reads the connection's next message.
            send: Sends a message on the connection.

        Raises:
            _BodyTooLarge: the body passed the limit after the response started.
        """
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        try:
            declared = _declared_length(scope)
        except ValueError:
            _log_refusal(scope, "its Content-Length is not a number of bytes")
            response = _error(status.HTTP_400_BAD_REQUEST, "Invalid Content-Length header")
            await response(scope, receive, send)
            return
        if declared is not None and declared > self.max_body_bytes:
            _log_refusal(
                scope,
                f"its Content-Length, {declared} bytes, is over the limit of "
                f"{self.max_body_bytes} bytes (OPAL_MAX_REQUEST_BODY_BYTES)",
            )
            await _too_large()(scope, receive, send)
            return
        await self._call_counting(scope, receive, send)

    async def _call_counting(self, scope: Scope, receive: Receive, send: Send) -> None:
        channel = _CountingChannel(scope, receive, send, self.max_body_bytes)
        try:
            await self.app(scope, channel.receive, channel.send)
        except _BodyTooLarge:
            if channel.response_started:
                raise
        if channel.too_large and not channel.response_started:
            await _too_large()(scope, receive, send)


def configure_request_body_limit(app: FastAPI, max_body_bytes: int) -> None:
    """Apply ``RequestBodyLimitMiddleware`` to ``app``; 0 sets no limit.

    Args:
        app: The FastAPI app.
        max_body_bytes: The largest request body accepted, in bytes.

    Raises:
        ValueError: ``max_body_bytes`` is negative.
    """
    if max_body_bytes < 0:
        msg = (
            f"OPAL_MAX_REQUEST_BODY_BYTES is {max_body_bytes}: set it to the "
            "largest request body the server accepts, in bytes, or 0 for no limit"
        )
        raise ValueError(msg)
    if max_body_bytes:
        app.add_middleware(RequestBodyLimitMiddleware, max_body_bytes=max_body_bytes)
