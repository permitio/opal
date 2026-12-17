import contextlib
import json
import logging

from opal_client.config import EngineLogFormat
from opal_client.logger import logger


def logging_level_from_string(level: str) -> int:
    """logger.log() requires an int logging level."""
    level = level.lower()
    if level == "info":
        return logging.INFO
    if level == "critical":
        return logging.CRITICAL
    if level == "fatal":
        return logging.FATAL
    if level == "error":
        return logging.ERROR
    if level in {"warning", "warn"}:
        return logging.WARNING
    if level == "debug":
        return logging.DEBUG
    # default
    return logging.INFO


async def log_engine_output_opa(
    line: bytes, logs_format: EngineLogFormat = EngineLogFormat.NONE
) -> None:
    if logs_format == EngineLogFormat.NONE:
        return
    try:
        log_line = json.loads(line)
        level = logging.getLevelName(logging_level_from_string(log_line.pop("level", "info")))
        msg = log_line.pop("msg", None)

        logged = False
        if logs_format == EngineLogFormat.MINIMAL:
            logged = log_event_name(level, msg)
        elif logs_format == EngineLogFormat.HTTP:
            logged = log_formatted_http_details(level, msg, log_line)

        # always fall back to log the entire line
        if not logged or logs_format == EngineLogFormat.FULL:
            log_entire_dict(level, msg, log_line)
    except json.JSONDecodeError:
        logger.info(line)


def log_event_name(level: str, msg: str | None) -> bool:
    if msg is not None:
        logger.log(level, "{msg: <20}", msg=msg)
        return True
    return False


def log_formatted_http_details(level: str, msg: str | None, log_line: dict) -> bool:
    method: str | None = log_line.pop("req_method", None)
    path: str | None = log_line.pop("req_path", None)
    status: int | None = log_line.pop("resp_status", None)

    if msg is None or method is None or path is None:
        return False

    if status is None:
        format = "{msg: <20} <fg #999>{method} {path}</>"
        logger.opt(colors=True).log(level, format, msg=msg, method=method, path=path)
    else:
        format = "{msg: <20} <fg #999>{method} {path} -> {status}</>"
        logger.opt(colors=True).log(level, format, msg=msg, method=method, path=path, status=status)

    return True


def log_entire_dict(level: str, msg: str | None, log_line: dict) -> bool:
    format = "<fg #999>{log_line}</>" if msg is None else "{msg: <20} <fg #bfbfbf>{log_line}</>"

    try:
        log_line = json.dumps(log_line)  # should be ok, originated in json
    except:
        pass  # fallback to dict
    logger.opt(colors=True).log(level, format, msg=msg, log_line=log_line)
    return True


async def log_engine_output_simple(line: bytes) -> None:
    with contextlib.suppress(UnicodeDecodeError):
        line = line.decode().strip()

    logger.info(line)
