"""A setting that stops opal-server or opal-client from starting.

A check that refuses logs its refusal at ERROR and raises ``StartRefused``.
Where uvicorn or gunicorn imports the app (``opal_server.main``,
``opal_client.main``), a setting OPAL cannot read or a ``ValueError`` while
the app is imported or created ends the process with
``START_REFUSED_EXIT_CODE``, the error written once and no Traceback:
uvicorn's supervisor (0.54 and later) and gunicorn's arbiter then stop
instead of starting the worker again, which would only refuse again.
gunicorn's master ends the same way on what it checks before any worker
exists (``scripts/gunicorn_conf.py``).

Importing this module reads no setting, so the app's modules can import it
before they read theirs.
"""

import sys
from typing import NoReturn

from loguru import logger
from opal_common.confi.confi import UnreadableSettingError

#: uvicorn's STARTUP_FAILURE and gunicorn's WORKER_BOOT_ERROR.
START_REFUSED_EXIT_CODE = 3


class StartRefused(ValueError):  # noqa: N818  # public name, raised and caught by name
    """A setting stops the start; the check that raised it logged it at ERROR."""


def refuse_to_start(refusal: str) -> NoReturn:
    """Log ``refusal`` at ERROR and stop the start.

    Raises:
        StartRefused: always, with ``refusal`` as its message.
    """
    logger.error(refusal)
    raise StartRefused(refusal)


def exit_refused(error: ValueError | UnreadableSettingError) -> NoReturn:
    """End the process with ``START_REFUSED_EXIT_CODE`` on ``error``.

    ``error`` stopped the app's import or creation. An
    ``UnreadableSettingError`` goes to stderr as Python writes it, one line:
    the setting it names may be one of the log's own. A ``StartRefused`` was
    logged by its check. Any other ``ValueError`` is
    logged here, at ERROR, on one line, and at DEBUG with its traceback,
    which says where a bug raised it; OPAL's logging is configured first when
    nothing in the process did, so neither record goes out through loguru's
    default handler, which shows DEBUG and the values of the traceback's
    variables.

    Raises:
        SystemExit: always, with ``START_REFUSED_EXIT_CODE``.
    """
    if isinstance(error, UnreadableSettingError):
        print(error.code, file=sys.stderr)  # noqa: T201  # one line, as Python writes it
    elif not isinstance(error, StartRefused):
        _configure_logs_once()
        logger.error("Cannot start: {error}", error=str(error))
        logger.opt(exception=error).debug("Where the start stopped:")
    sys.exit(START_REFUSED_EXIT_CODE)


def _configure_logs_once() -> None:
    # Imported here: opal_common.logger reads OPAL's settings when it is
    # imported, and this module must not.
    from opal_common.logger import configure_logs, logs_configured  # noqa: PLC0415  # see above

    if not logs_configured():
        configure_logs()
