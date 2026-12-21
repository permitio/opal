# loguru's Logger and Record exist only in its type stubs: the annotations stay strings.
from __future__ import annotations

import logging
import sys
from typing import TYPE_CHECKING

from loguru import logger
from opal_common.confi.confi import describe_settings_source
from opal_common.config import opal_common_config
from opal_common.http_utils import redact_sensitive_text
from opal_common.logging_utils.errors import root_error
from opal_common.logging_utils.filter import ModuleFilter
from opal_common.logging_utils.formatter import Formatter
from opal_common.logging_utils.intercept import InterceptHandler
from opal_common.logging_utils.scrubbing import (
    CredentialScrubbingFileSink,
    CredentialScrubbingStream,
    escape_control_characters,
    scrub_handler_error_reports,
)
from opal_common.logging_utils.thirdparty import hijack_uvicorn_logs
from opal_common.monitoring.apm import fix_ddtrace_logging

if TYPE_CHECKING:
    from loguru import Logger, Record

__all__ = ["configure_logs", "get_logger", "logger", "logs_configured"]


def _scrub_record_message(record: Record) -> None:
    r"""Loguru patcher: mask credentials in every record before it reaches any sink.

    It masks credentials (URL userinfo, sensitive query params, Authorization
    header values, Bearer/Basic tokens) in the record's message and in its
    top-level ``str`` extra values.

    The extra values matter because loguru also stores every keyword argument
    of a log call in ``record["extra"]``, which a ``serialize=True`` sink
    dumps even when the message does not reference it.

    Runs once per record (order-independent across sinks), so it also protects
    any sink added later. configure_logs' own sinks are *additionally* wrapped
    (``CredentialScrubbingStream``, ``CredentialScrubbingFileSink``) to scrub
    rendered exception tracebacks and non-``str`` extra values, which this pass
    does not touch.

    Control characters in the same values are then escaped (``\n`` and so
    on), so that a logged value, such as a scope id or a reason taken from a
    request, cannot start a line of its own. A traceback keeps its lines.

    A record whose exception is tenacity's ``RetryError`` gets the exception of the
    last attempt instead, with that exception's traceback: the wrapper says only
    that the retries are over, and its traceback ends in tenacity.
    """
    exception = record.get("exception")
    if exception is not None and exception.value is not None:
        error = root_error(exception.value)
        if error is not exception.value:
            record["exception"] = type(exception)(type(error), error, error.__traceback__)
    message = record.get("message")
    if message:
        record["message"] = _scrub(message)
    extra = record.get("extra")
    if extra:
        for key, value in extra.items():
            if isinstance(value, str):
                extra[key] = _scrub(value)


def _scrub(text: str) -> str:
    # Masking first: its patterns end a URL or a token at a newline.
    return escape_control_characters(redact_sensitive_text(text))


_logs_configured = False


def logs_configured() -> bool:
    """Whether configure_logs() has run in this process."""
    return _logs_configured


def configure_logs() -> None:
    """Takeover process logs and create a logger with Loguru according to the configuration."""
    global _logs_configured  # noqa: PLW0603  # a once-per-process flag
    fix_ddtrace_logging()

    intercept_handler = InterceptHandler()
    formatter = Formatter(opal_common_config.LOG_FORMAT)
    module_filter = ModuleFilter(
        include_list=opal_common_config.LOG_MODULE_INCLUDE_LIST,
        exclude_list=opal_common_config.LOG_MODULE_EXCLUDE_LIST,
    )
    logging.basicConfig(handlers=[intercept_handler], level=0, force=True)

    if opal_common_config.LOG_PATCH_UVICORN_LOGS:
        # Monkey patch UVICORN to use our logger
        hijack_uvicorn_logs(intercept_handler)
    # Clean slate
    logger.remove()
    # Mask credentials in every record's message and str extras, for all sinks.
    logger.configure(patcher=_scrub_record_message)
    # And in loguru's own report of a sink that fails, which it writes to stderr.
    scrub_handler_error_reports()
    # Logger configuration
    pipe = sys.stderr if opal_common_config.LOG_PIPE_TO_STDERR else sys.stdout
    # Wrap the stream so credentials are masked in the final formatted record -
    # including third-party exception tracebacks (e.g. aiohttp rendering
    # ``https://user:pw@host?token=...``) that the model-layer redaction cannot
    # reach. The file sink below is wrapped the same way; the patcher above
    # covers message/extra for any other sink.
    logger.add(
        CredentialScrubbingStream(pipe),
        filter=module_filter.filter,
        format=formatter.format,
        level=opal_common_config.LOG_LEVEL,
        backtrace=opal_common_config.LOG_TRACEBACK,
        diagnose=opal_common_config.LOG_DIAGNOSE,
        colorize=opal_common_config.LOG_COLORIZE,
        serialize=opal_common_config.LOG_SERIALIZE,
    )
    # log to a file
    if opal_common_config.LOG_TO_FILE:
        logger.add(
            CredentialScrubbingFileSink(
                opal_common_config.LOG_FILE_PATH,
                compression=opal_common_config.LOG_FILE_COMPRESSION,
                retention=opal_common_config.LOG_FILE_RETENTION,
                rotation=opal_common_config.LOG_FILE_ROTATION,
            ),
            serialize=opal_common_config.LOG_FILE_SERIALIZE,
            level=opal_common_config.LOG_FILE_LEVEL,
            # As the stream sink: loguru's defaults (backtrace and diagnose on)
            # would write frame-local variable values into the file.
            backtrace=opal_common_config.LOG_TRACEBACK,
            diagnose=opal_common_config.LOG_DIAGNOSE,
            colorize=False,
        )
    if not _logs_configured:
        logger.log(*describe_settings_source())
    _logs_configured = True


def get_logger(_name: str = "") -> Logger:
    """Backward compatibility to old get_logger."""
    return logger
