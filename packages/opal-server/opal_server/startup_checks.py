"""Whether opal-server may start with its webhook secret, SSH settings, keys and scope settings.

The settings are the webhook secret it has, the SSH settings of its policy
repository outside scopes mode, its key pair and revoked token ids, and, in
scopes mode, its scope settings. The
server checks them at startup (``OpalServer``), and so do the places that run
before a worker exists (``server_start_refusal``): ``opal-server run``, before
it starts an engine, and gunicorn's master, before it starts a worker; in scopes
mode the master's scope preload checks them instead, before it clones.
"""

from opal_common.authentication.revoked_token_ids import revoked_token_ids_refusal
from opal_common.authentication.signer import key_pair_problem
from opal_common.authentication.startup_check import (
    SERVER_KEY_SETTINGS,
    auth_settings_refusal,
    public_key_refusal,
)
from opal_common.config import opal_common_config
from opal_common.git_utils.env import validate_git_ssh_settings
from opal_common.logger import configure_logs, logger, logs_configured
from opal_common.start_refusal import refuse_to_start
from opal_server.config import PolicySourceTypes, opal_server_config
from opal_server.git_cli import validate_git_cli_settings
from opal_server.scopes.last_policy import validate_keep_last_policy_settings
from opal_server.scopes.missing_scope import validate_missing_scope_settings
from opal_server.scopes.readiness import validate_required_repos
from opal_server.scopes.record_encryption import validate_record_key_settings
from opal_server.scopes.source_url import validate_source_url_settings

# The shortest OPAL_POLICY_REPO_WEBHOOK_SECRET the server takes without a warning.
WEBHOOK_SECRET_MIN_CHARS = 16


def _webhook_secret_is_weak() -> bool:
    """Whether ``POST /webhook`` checks git webhooks against a missing or short secret.

    A short secret is one shorter than ``WEBHOOK_SECRET_MIN_CHARS``, for a route
    that starts policy checks for git webhooks. With an API policy source the
    route takes a datasource token instead, and there is nothing to check.
    Without ``OPAL_POLICY_REPO_URL`` (a data-only server, or a scopes server
    with no default scope) the route answers every git webhook "ignored" and
    starts no check, so there is nothing to check either.
    """
    if PolicySourceTypes.Git != opal_server_config.POLICY_SOURCE_TYPE:
        return False
    # The route's own condition for starting a check (policy/webhook/api.py).
    if opal_server_config.POLICY_REPO_URL in (None, ""):
        return False
    secret = opal_server_config.POLICY_REPO_WEBHOOK_SECRET or ""
    return not secret or len(secret) < WEBHOOK_SECRET_MIN_CHARS


def webhook_secret_refusal() -> str | None:
    """Why the webhook secret may not start the server.

    Without a secret ``POST /webhook`` takes any request; a short one can be
    guessed. The route takes requests on a server that only polls too. The
    refusal never names the secret or its length.

    Returns:
        The refusal, which names both ways out, when the server has a git
        policy repository (``OPAL_POLICY_REPO_URL``), its secret is missing
        or shorter than ``WEBHOOK_SECRET_MIN_CHARS``, authentication is on,
        and ``OPAL_POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET`` requires a
        strong secret; else None.
    """
    if (
        not _webhook_secret_is_weak()
        or not opal_server_config.POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET
        or opal_common_config.AUTH_DISABLED
    ):
        return None
    problem = (
        f"shorter than {WEBHOOK_SECRET_MIN_CHARS} characters, so it can be guessed"
        if opal_server_config.POLICY_REPO_WEBHOOK_SECRET not in (None, "")
        else "not set, so POST /webhook would take any request"
    )
    return (
        f"Cannot start: OPAL_POLICY_REPO_WEBHOOK_SECRET is {problem}. Set a "
        f"random secret of at least {WEBHOOK_SECRET_MIN_CHARS} characters, here "
        "and in the git service's webhook. A server that only polls the "
        "repository takes POST /webhook too: it can set any random secret of "
        "that length. To start anyway, set "
        "OPAL_POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET=false."
    )


def refuse_to_start_on_webhook_secret() -> None:
    """Stop a server whose webhook secret may not start it, with an ERROR first.

    See ``webhook_secret_refusal``.

    Raises:
        StartRefusedError: the refusal.
    """
    refusal = webhook_secret_refusal()
    if refusal is not None:
        refuse_to_start(refusal)


def policy_repo_ssh_refusal(*, init_policy_watcher: bool) -> str | None:
    """Why the SSH settings of the policy repository may not start the server.

    They may not when, outside scopes mode, with the policy watcher on
    (``init_policy_watcher``) and a git policy source, ssh cannot use
    GIT_SSH_KNOWN_HOSTS (or the record beside GIT_SSH_KEY_FILE, with a key), or
    GIT_SSH_KNOWN_HOSTS without a key would replace the environment's
    GIT_SSH_COMMAND. A watcher started anyway could not clone.

    Args:
        init_policy_watcher: Whether the server starts the policy watcher.

    Returns:
        The refusal, which names the setting, or None.
    """
    if (
        opal_server_config.SCOPES
        or not init_policy_watcher
        or PolicySourceTypes.Git != opal_server_config.POLICY_SOURCE_TYPE
    ):
        return None
    try:
        validate_git_ssh_settings(
            opal_server_config.POLICY_REPO_URL or "",
            opal_server_config.POLICY_REPO_SSH_KEY,
        )
    except ValueError as e:
        return f"Cannot start with this policy repository: {e}"
    return None


def refuse_to_start_on_policy_repo_ssh(*, init_policy_watcher: bool) -> None:
    """Stop a server whose policy repository's SSH settings may not start it.

    It logs an ERROR first. See ``policy_repo_ssh_refusal``.

    Args:
        init_policy_watcher: Whether the server starts the policy watcher.

    Raises:
        StartRefusedError: the refusal.
    """
    refusal = policy_repo_ssh_refusal(init_policy_watcher=init_policy_watcher)
    if refusal is not None:
        refuse_to_start(refusal)


def signer_refusal() -> str | None:
    """Why the revoked token ids or the key pair may not start the server.

    As a worker refuses them when it makes its token signer.

    Returns:
        The refusal, which names the settings at fault, or None.
    """
    return revoked_token_ids_refusal(opal_server_config.AUTH_REVOKED_TOKEN_IDS) or key_pair_problem(
        opal_server_config.AUTH_PRIVATE_KEY,
        opal_common_config.AUTH_PUBLIC_KEY,
        opal_common_config.AUTH_JWT_ALGORITHM,
    )


def refuse_to_start_on_signer() -> None:
    """Stop a server whose token signer could not be made, with an ERROR first.

    See ``signer_refusal``.

    Raises:
        StartRefusedError: the refusal.
    """
    refusal = signer_refusal()
    if refusal is not None:
        refuse_to_start(refusal)


def check_webhook_secret() -> None:
    """Stop the server when ``POST /webhook`` would check git webhooks against a weak secret.

    A weak secret is no secret, or one shorter than
    ``WEBHOOK_SECRET_MIN_CHARS``, for a route that would start policy checks for
    git webhooks. It logs a WARNING instead with
    ``OPAL_POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET`` off, or with
    ``OPAL_AUTH_DISABLED=true``, when every route is open anyway.

    The secret and its length are never logged.

    Raises:
        ValueError: the secret is missing or short, authentication is on,
            and the setting requires a strong secret; an ERROR names both
            settings first.
    """
    refuse_to_start_on_webhook_secret()
    if not _webhook_secret_is_weak():
        return
    if opal_server_config.POLICY_REPO_WEBHOOK_SECRET in (None, ""):
        logger.warning(
            "POST /webhook takes any request: OPAL_POLICY_REPO_WEBHOOK_SECRET is not "
            "set, so anyone who can reach the server can trigger a policy fetch. Set "
            "it to a random secret of at least {min_chars} characters, and the same "
            "secret in the git service's webhook.",
            min_chars=WEBHOOK_SECRET_MIN_CHARS,
        )
    else:
        logger.warning(
            "POST /webhook checks git webhooks against an "
            "OPAL_POLICY_REPO_WEBHOOK_SECRET shorter than {min_chars} characters, "
            "which can be guessed. Set a random secret of at least {min_chars} "
            "characters, here and in the git service's webhook.",
            min_chars=WEBHOOK_SECRET_MIN_CHARS,
        )


def check_scopes_settings() -> None:
    """Stop a scopes server whose scope settings cannot work.

    The settings are its git settings, ``OPAL_SCOPES_GIT_ALLOWED_HOSTS``,
    ``OPAL_SCOPES_READY_REQUIRED_REPOS``, the missing-scope settings,
    ``OPAL_SCOPES_KEEP_LAST_POLICY`` and ``OPAL_SCOPES_SECRETS_KEY`` with
    ``OPAL_SCOPES_SECRETS_OLD_KEYS``, in that order. A worker runs these checks
    at startup, and so do the two places that run before one exists. Without
    ``OPAL_SCOPES`` none of them checks anything.

    Raises:
        ValueError: the first check that refuses; its message names the
            setting.
    """
    validate_git_cli_settings()
    validate_source_url_settings()
    validate_required_repos()
    validate_missing_scope_settings()
    validate_keep_last_policy_settings()
    validate_record_key_settings()


def scopes_settings_refusal() -> str | None:
    """Why the scope settings may not start the server.

    The refusal is the message of the first check of ``check_scopes_settings``
    that refuses. In scopes mode it configures OPAL's logging first, unless
    something in the process did: what the checks log then goes out as a
    worker's log does, never through loguru's default handler.

    Returns:
        The refusal, or None; always None without ``OPAL_SCOPES``, where no
        check runs.
    """
    if not opal_server_config.SCOPES:
        return None
    if not logs_configured():
        configure_logs()
    try:
        check_scopes_settings()
    except ValueError as e:
        return str(e)
    return None


def server_start_refusal() -> str | None:
    """Why the server's settings may not start it, asked before a worker exists.

    The refusal is the first of the checks above, in the order a worker runs
    them at startup, so both refuse with the same error first. A worker checks
    a few more settings, such as ``OPAL_CLIENT_LOAD_LIMIT_NOTATION``, where it
    uses them.

    Returns:
        The refusal, or None.
    """
    return (
        auth_settings_refusal(SERVER_KEY_SETTINGS)
        or public_key_refusal()
        or scopes_settings_refusal()
        or policy_repo_ssh_refusal(init_policy_watcher=opal_server_config.REPO_WATCHER_ENABLED)
        or signer_refusal()
        or webhook_secret_refusal()
    )
