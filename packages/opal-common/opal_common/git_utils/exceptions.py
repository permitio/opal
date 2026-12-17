class GitFailed(Exception):  # noqa: N818  # a public name callers catch
    """An exception we throw on git failures that are caused by wrong assumptions.

    i.e: we want to track a non-existing branch, or git url is not
    valid. Its message is that of the exception it wraps.
    """

    def __init__(self, exc: Exception) -> None:
        super().__init__(str(exc))
