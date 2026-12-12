from opal_common.logger import configure_logs, logger
from opal_common.start_refusal import exit_refused


def post_fork(server, worker):
    """This hook takes effect if we are using gunicorn to run OPAL."""
    pass


def when_ready(server):
    # This runs in the gunicorn MASTER, before any worker configured logging.
    # Without configure_logs() the master logs with loguru's defaults (DEBUG
    # level, plaintext, diagnose=True, no credential scrubbing) while the
    # scopes preload logs per-scope git chatter and git errors that can carry
    # the remote URL and its auth. Called before the import so nothing the
    # import might log reaches the default handler either. It also routes
    # stdlib (third-party) logging into loguru.
    configure_logs()

    # Read the client's settings here, as the server's import below reads the
    # server's: a boolean setting that cannot be read then ends gunicorn. In a
    # worker it would end only the worker, with exit code 1, and gunicorn would
    # start another one without end.
    try:
        import opal_client.config  # noqa: F401
    except ImportError:
        # Not opal client
        pass

    try:
        import opal_server.scopes.task
    except ImportError:
        # Not opal server
        return

    # A setting the preload refuses ends the master as it ends a worker: the
    # refusal logged once, no Traceback, exit code 3.
    try:
        opal_server.scopes.task.ScopesPolicyWatcherTask.preload_scopes()
    except ValueError as error:
        exit_refused(error)
    logger.warning("Finished pre loading scopes...")
