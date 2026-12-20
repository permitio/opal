import logging

logger = logging.getLogger("opal.fetcher")


def get_logger(name: str) -> logging.Logger:
    """The fetcher's logger for ``name``: a child of the ``opal.fetcher`` logger."""
    return logger.getChild(name)
