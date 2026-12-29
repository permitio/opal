import contextlib
import json
import logging

from opal_client.config import EngineLogFormat
from opal_common.logger import logger

_LOGGING_LEVELS = {
    "info": logging.INFO,
    "critical": logging.CRITICAL,
    "fatal": logging.FATAL,
    "error": logging.ERROR,
    "warning": logging.WARNING,
    "warn": logging.WARNING,
    "debug": logging.DEBUG,
}


def logging_level_from_string(level: str) -> int:
    """logger.log() requires an int logging level."""
    # an unknown level is logged as info
    return _LOGGING_LEVELS.get(level.lower(), logging.INFO)


async def log_engine_output_opa(
    line: bytes, logs_format: EngineLogFormat = EngineLogFormat.NONE
) -> None:
    """Logs a line of OPA's output in the given format; one that is no log record as text."""
    if logs_format == EngineLogFormat.NONE:
        return
    try:
        log_line = json.loads(line)
    except ValueError, RecursionError:  # not JSON, not UTF-8, or more than Python reads
        log_line = None
    if not isinstance(log_line, dict):
        await log_engine_output_simple(line)
        return

    level = logging.getLevelName(logging_level_from_string(str(log_line.pop("level", "info"))))
    msg = log_line.pop("msg", None)

    logged = False
    if logs_format == EngineLogFormat.MINIMAL:
        logged = log_event_name(level, msg)
    elif logs_format == EngineLogFormat.HTTP:
        logged = log_formatted_http_details(level, msg, log_line)

    # always fall back to log the entire line
    if not logged or logs_format == EngineLogFormat.FULL:
        log_entire_dict(level, msg, log_line)


def log_event_name(level: str, msg: str | None) -> bool:
    """Logs the event's message alone; returns whether there was one."""
    if msg is not None:
        logger.log(level, "{msg: <20}", msg=msg)
        return True
    return False


def log_formatted_http_details(level: str, msg: str | None, log_line: dict[str, object]) -> bool:
    """Logs the event's message with its HTTP method, path and status.

    Returns:
        Whether it was logged: not when the line has no message, method or path.
    """
    method = log_line.pop("req_method", None)
    path = log_line.pop("req_path", None)
    status = log_line.pop("resp_status", None)

    if msg is None or method is None or path is None:
        return False

    if status is None:
        message_format = "{msg: <20} <fg #999>{method} {path}</>"
        logger.opt(colors=True).log(level, message_format, msg=msg, method=method, path=path)
    else:
        message_format = "{msg: <20} <fg #999>{method} {path} -> {status}</>"
        logger.opt(colors=True).log(
            level, message_format, msg=msg, method=method, path=path, status=status
        )

    return True


def log_entire_dict(level: str, msg: str | None, log_line: dict[str, object]) -> bool:
    """Logs the event's message with the rest of the line as JSON; returns True."""
    message_format = (
        "<fg #999>{log_line}</>" if msg is None else "{msg: <20} <fg #bfbfbf>{log_line}</>"
    )

    logged_line: dict[str, object] | str = log_line
    with contextlib.suppress(BaseException):  # fallback to dict
        logged_line = json.dumps(log_line)  # should be ok, originated in json
    logger.opt(colors=True).log(level, message_format, msg=msg, log_line=logged_line)
    return True


async def log_engine_output_simple(line: bytes) -> None:
    """Logs a line of the engine's output as text."""
    logger.info(line.decode(errors="replace").strip())
