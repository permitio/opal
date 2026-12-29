import importlib

# gunicorn's get_arity runs inspect.signature on each hook, which evaluates its annotations.
from gunicorn.arbiter import Arbiter  # noqa: TC002  # see above
from gunicorn.workers.base import Worker  # noqa: TC002  # see above
from opal_common.authentication.revoked_token_ids import revoked_token_ids_refusal
from opal_common.authentication.startup_check import (
    CLIENT_KEY_SETTINGS,
    auth_settings_refusal,
    public_key_refusal,
)
from opal_common.logger import configure_logs, logger
from opal_common.start_refusal import exit_refused, refuse_to_start


def post_fork(server: Arbiter, worker: Worker) -> None:
    """This hook takes effect if we are using gunicorn to run OPAL."""


def when_ready(_server: Arbiter) -> None:
    """Check the settings, and preload the scopes, in the gunicorn master once it is ready."""
    # This runs in the gunicorn MASTER, before any worker configured logging.
    # Without configure_logs() the master logs with loguru's defaults (DEBUG
    # level, plaintext, diagnose=True, no credential scrubbing) while the
    # scopes preload logs per-scope git chatter and git errors that can carry
    # the remote URL and its auth. Called before the import so nothing the
    # import might log reaches the default handler either. It also routes
    # stdlib (third-party) logging into loguru.
    configure_logs()

    # Before any worker exists, a setting a worker would refuse ends gunicorn
    # here as it ends a worker: the refusal logged once, no Traceback, exit
    # code 3. In the workers each would log it. A setting that cannot be read
    # ends gunicorn too, with exit code 1: in a worker it would end only the
    # worker, and gunicorn would start another one without end.
    try:
        _check_client_settings()
        _check_server_settings_and_preload_scopes()
    except ValueError as error:
        exit_refused(error)


def _check_client_settings() -> None:
    """Read the client's settings, and refuse as ``opal-client run`` does.

    Raises:
        ValueError: a setting stops the client's start.
    """
    try:
        # The import reads the client's settings.
        settings = importlib.import_module("opal_client.config").opal_client_config
    except ImportError:
        # Not opal client
        return
    refusal = (
        auth_settings_refusal(CLIENT_KEY_SETTINGS)
        or public_key_refusal()
        or revoked_token_ids_refusal(settings.AUTH_REVOKED_TOKEN_IDS)
    )
    if refusal is not None:
        refuse_to_start(refusal)


def _check_server_settings_and_preload_scopes() -> None:
    """Read the server's settings, refuse as ``opal-server run`` does, and preload the scopes.

    The preload clones the scopes' repositories.

    Raises:
        ValueError: a setting stops the server's start.
    """
    # opal-server is not installed beside opal-client: imported only when it is.
    try:
        import opal_server.scopes.task  # noqa: PLC0415  # see above
    except ImportError:
        # Not opal server
        return
    from opal_server.config import opal_server_config  # noqa: PLC0415  # see above
    from opal_server.startup_checks import server_start_refusal  # noqa: PLC0415  # see above

    # In scopes mode the preload runs these checks itself, before it clones.
    if not opal_server_config.SCOPES:
        refusal = server_start_refusal()
        if refusal is not None:
            refuse_to_start(refusal)
    opal_server.scopes.task.ScopesPolicyWatcherTask.preload_scopes()
    logger.warning("Finished pre loading scopes...")
