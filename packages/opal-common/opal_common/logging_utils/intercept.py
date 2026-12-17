import inspect
import logging
from typing import override

from loguru import logger


class InterceptHandler(logging.Handler):
    """A logging handler that passes standard-library log records to loguru."""

    @override
    def emit(self, record: logging.LogRecord) -> None:
        # Get corresponding Loguru level if it exists
        try:
            level = logger.level(record.levelname).name
        except ValueError:
            level = record.levelno

        # Find caller from where originated the logged message: walk up from
        # this frame, past the logging module and any import machinery. A logging
        # method called straight from C has no frame outside them, so the walk
        # stops at the last frame.
        frame, depth = inspect.currentframe(), 0
        while frame and frame.f_back:
            filename = frame.f_code.co_filename
            is_logging = filename == logging.__file__
            is_frozen = "importlib" in filename and "_bootstrap" in filename
            if depth > 0 and not (is_logging or is_frozen):
                break
            frame = frame.f_back
            depth += 1

        logger.opt(depth=depth, exception=record.exc_info).log(level, record.getMessage())
