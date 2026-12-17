import functools
import logging

# module_annotations_test evaluates log_exception's annotations.
from collections.abc import Callable  # noqa: TC003  # see above

_ROOT_LOGGER = logging.getLogger()


def log_exception[**P, R](
    logger: logging.Logger = _ROOT_LOGGER, *, rethrow: bool = True
) -> Callable[[Callable[P, R]], Callable[P, R | None]]:
    """A decorator that logs any exception the decorated function raises.

    Args:
        logger: The logger to write the exception to; the root logger by default.
        rethrow: Raise the exception again after logging it; when False, the
            decorated function returns None instead.

    Returns:
        The decorator.
    """

    def deco(func: Callable[P, R]) -> Callable[P, R | None]:
        @functools.wraps(func)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> R | None:
            try:
                return func(*args, **kwargs)
            except Exception as e:
                logger.exception(e)  # noqa: TRY401  # the log line is the exception's own text
                if rethrow:
                    raise
                return None

        return wrapper

    return deco
