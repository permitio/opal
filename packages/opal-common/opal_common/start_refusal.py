"""A setting that stops opal-server or opal-client from starting.

A check that refuses logs its refusal at ERROR and raises ``StartRefused``.
Where uvicorn or gunicorn imports the app (``opal_server.main``,
``opal_client.main``), a ``ValueError`` from the app's creation ends the
process with ``START_REFUSED_EXIT_CODE``, the refusal logged once and no
Traceback: uvicorn's supervisor (0.54 and later) and gunicorn's arbiter then
stop instead of starting the worker again, which would only refuse again.
gunicorn's master ends the same way on a refusal of the scope preload
(``scripts/gunicorn_conf.py``).
"""

import sys
from typing import NoReturn

from opal_common.logger import logger

#: uvicorn's STARTUP_FAILURE and gunicorn's WORKER_BOOT_ERROR.
START_REFUSED_EXIT_CODE = 3


class StartRefused(ValueError):
    """A setting stops the start; the check that raised it logged it at
    ERROR."""


def refuse_to_start(refusal: str) -> NoReturn:
    """Log ``refusal`` at ERROR and stop the start.

    Raises:
        StartRefused: always, with ``refusal`` as its message.
    """
    logger.error(refusal)
    raise StartRefused(refusal)


def exit_refused(error: ValueError) -> NoReturn:
    """End the process on ``error``, which stopped the app's creation, with
    ``START_REFUSED_EXIT_CODE``. A ``StartRefused`` was logged by its check;
    any other ``ValueError`` is logged here, at ERROR, on one line, and at
    DEBUG with its traceback, which says where a bug raised it.

    Raises:
        SystemExit: always, with ``START_REFUSED_EXIT_CODE``.
    """
    if not isinstance(error, StartRefused):
        logger.error("Cannot start: {error}", error=str(error))
        logger.opt(exception=error).debug("Where the start stopped:")
    sys.exit(START_REFUSED_EXIT_CODE)
