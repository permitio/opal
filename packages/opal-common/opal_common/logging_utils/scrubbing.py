import contextlib
import os  # noqa: TC003  # inspect.signature evaluates signatures at runtime
import re
import sys
import traceback
from typing import TYPE_CHECKING, Any, TextIO

from loguru import logger
from opal_common.http_utils import redact_sensitive_text

if TYPE_CHECKING:
    from loguru import Message
else:
    # only loguru's type stub defines Message; inspect.signature evaluates signatures at runtime
    Message = str

#: C0 controls but the tab, DEL, C1 controls, and the Unicode line and
#: paragraph separators: each can end a log line or drive a terminal.
_CONTROL_CHARACTER_RE = re.compile("[\x00-\x08\x0a-\x1f\x7f-\x9f\u2028\u2029]")
_SHORT_ESCAPES = {"\n": "\\n", "\r": "\\r"}
#: The highest code point written as a two-digit ``\\xNN`` escape.
_LAST_BYTE = 0xFF


def _escape(match: re.Match[str]) -> str:
    char = match.group(0)
    if char in _SHORT_ESCAPES:
        return _SHORT_ESCAPES[char]
    if ord(char) <= _LAST_BYTE:
        return f"\\x{ord(char):02x}"
    return f"\\u{ord(char):04x}"


def escape_control_characters(text: str) -> str:
    r"""``text`` with each control character (but the tab) written as an escape.

    The escape is Python-style, such as ``\\n`` or ``\\x1b``. A logged value
    then cannot start a line that reads as a log record of its own, or send
    escape sequences to a terminal.
    """
    return _CONTROL_CHARACTER_RE.sub(_escape, text)


def _report_handler_error(
    self: object, record: object = None, *, exception: BaseException | None = None
) -> None:
    """Loguru's report of an error in a handler (a sink that raised).

    The report is as loguru writes it, with credentials masked and written in
    one piece. It replaces loguru's ``ErrorInterceptor.print``, so ``self`` is
    loguru's interceptor.
    """
    stream = sys.stderr
    if not stream:
        return
    if exception is None:
        error_type, error, error_traceback = sys.exc_info()
    else:
        error_type, error, error_traceback = (
            type(exception),
            exception,
            exception.__traceback__,
        )
    try:
        record_text = str(record)
    except Exception:  # noqa: BLE001  # as loguru's report: str(record) may raise anything
        record_text = "/!\\ Unprintable record /!\\"
    report = "".join(
        [
            f"--- Logging error in Loguru Handler #{getattr(self, '_handler_id', '?')} ---\n",
            f"Record was: {record_text}\n",
            *traceback.format_exception(error_type, error, error_traceback),
            "--- End of logging error ---\n",
        ]
    )
    with contextlib.suppress(OSError):
        stream.write(redact_sensitive_text(report))


# Whether scrub_handler_error_reports has warned that it could not replace
# loguru's report.
_warned_about_the_error_report = False


def scrub_handler_error_reports() -> None:
    """Masks credentials in loguru's stderr report of a failing sink.

    loguru reports the error with the record's repr (extra values the
    patcher leaves as they are, the exception) and the traceback,
    straight to sys.stderr, past every scrubbing sink. This replaces
    that report, process-wide and for every handler, with the same text,
    masked. Calling it again does nothing.
    """
    global _warned_about_the_error_report  # noqa: PLW0603  # a once-per-process flag
    # Private loguru API (loguru is capped below 0.9 for it): a release that
    # moves it leaves the report as loguru writes it, with a WARNING.
    try:
        from loguru._error_interceptor import ErrorInterceptor  # noqa: PLC0415  # see above
    except ImportError:
        error_interceptor = None
    else:
        error_interceptor = ErrorInterceptor
    if error_interceptor is None or not callable(getattr(error_interceptor, "print", None)):
        if not _warned_about_the_error_report:
            _warned_about_the_error_report = True
            logger.warning(
                "This loguru has no loguru._error_interceptor.ErrorInterceptor.print: "
                "its report of a log sink that fails is written to stderr as it is, "
                "not masked"
            )
        return
    error_interceptor.print = _report_handler_error


class CredentialScrubbingStream:
    """A writable-stream wrapper that masks credentials in every log record.

    It masks credentials (URL userinfo, sensitive query params, Authorization
    header values, Bearer/Basic tokens) in every fully-formatted log record
    before it reaches the underlying stream.

    This is the catch-all that the model-layer redaction (``RedactedReprMixin``)
    cannot provide: third-party exceptions - most notably aiohttp
    ``ClientResponseError`` - render the full request URL
    (``https://user:pw@host/path?token=...``) inside the traceback that loguru
    formats into the ``{exception}`` slot. The leaking object is not an OPAL
    model, so masking ``repr()`` does nothing for it.

    Because loguru hands a stream sink the *final* formatted text (message +
    traceback, and the JSON blob when ``serialize=True``), scrubbing on
    ``write`` covers every record shape on this sink. ``redact_sensitive_text``
    is idempotent, so the explicit call-site redaction upstream is unaffected.

    Note: this wraps a *stream* sink. loguru's path-based file sink (with
    rotation/retention) opens the file itself, so it is scrubbed by
    ``CredentialScrubbingFileSink`` instead.
    """

    def __init__(self, stream: TextIO) -> None:
        self._stream = stream

    def write(self, message: str) -> int:
        """Write ``message`` to the wrapped stream, with credentials masked.

        Returns:
            What the wrapped stream's ``write`` returns.
        """
        return self._stream.write(redact_sensitive_text(message))

    def flush(self) -> None:
        """Flush the wrapped stream, if it can be flushed."""
        # loguru flushes the sink after each record when possible.
        flush = getattr(self._stream, "flush", None)
        if callable(flush):
            flush()

    def __getattr__(self, name: str) -> object:
        # Delegate everything else (isatty/fileno/encoding/...) to the wrapped
        # stream so loguru treats this exactly like the underlying stream.
        return getattr(self._stream, name)


class CredentialScrubbingFileSink:
    """Loguru's rotating file sink, with credentials masked in every record.

    Credentials are masked in every fully-formatted record before it is
    written.

    ``logger.add(path, rotation=..., retention=..., compression=...)`` builds
    the file sink from a path, so there is no stream to wrap with
    ``CredentialScrubbingStream``. This builds the same loguru ``FileSink`` and
    is added to loguru as a stream sink instead, so the file gets the same
    masking as the stream: message, extra values of any type, and rendered
    tracebacks.
    """

    def __init__(self, path: str | os.PathLike[str], **file_sink_kwargs: Any) -> None:
        # FileSink is private loguru API. Imported here, not at module level,
        # so a loguru release that moves it breaks only LOG_TO_FILE, which
        # then stops rather than write the file unmasked.
        try:
            from loguru._file_sink import FileSink  # noqa: PLC0415  # see above
        except ImportError as error:
            msg = (
                "OPAL_LOG_TO_FILE needs loguru's private loguru._file_sink.FileSink, "
                "which this loguru does not have: install loguru<0.9 (as opal-common "
                "requires), or turn OPAL_LOG_TO_FILE off"
            )
            raise RuntimeError(msg) from error

        self._sink = FileSink(path, **file_sink_kwargs)
        #: loguru reads these from a stream sink; a path sink gets them the
        #: same way (the FileSink's encoding, the path as the handler's name).
        self.encoding = self._sink.encoding
        self.name = repr(str(path))

    def write(self, message: Message) -> None:
        """Write a formatted record to the file, with credentials masked."""
        # loguru's Message is a str carrying its record; time-based rotation
        # reads message.record["time"], so the masked text keeps it.
        scrubbed = type(message)(redact_sensitive_text(message))
        scrubbed.record = message.record
        self._sink.write(scrubbed)

    def stop(self) -> None:
        """Stop the file sink."""
        # loguru calls this on logger.remove(); it closes the file.
        self._sink.stop()
