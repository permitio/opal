"""Whether opal-server may start with the webhook secret it has.

The server checks it at startup (``OpalServer``), and so do the two places
that run before a worker exists: ``opal-server run``, before it starts an
engine, and the scope preload in gunicorn's master, before it clones.
"""

from typing import Optional

from opal_common.config import opal_common_config
from opal_common.logger import logger
from opal_server.config import PolicySourceTypes, opal_server_config

# The shortest OPAL_POLICY_REPO_WEBHOOK_SECRET the server takes without a warning.
WEBHOOK_SECRET_MIN_CHARS = 16


def _webhook_secret_is_weak() -> bool:
    """Whether ``POST /webhook`` starts policy checks for git webhooks that it
    checks against a missing secret or one shorter than
    ``WEBHOOK_SECRET_MIN_CHARS``.

    With an API policy source the route takes a datasource token instead,
    and there is nothing to check. Without ``OPAL_POLICY_REPO_URL`` (a
    data-only server, or a scopes server with no default scope) the route
    answers every git webhook "ignored" and starts no check, so there is
    nothing to check either.
    """
    if opal_server_config.POLICY_SOURCE_TYPE != PolicySourceTypes.Git:
        return False
    # The route's own condition for starting a check (policy/webhook/api.py).
    if not opal_server_config.POLICY_REPO_URL:
        return False
    secret = opal_server_config.POLICY_REPO_WEBHOOK_SECRET
    return not secret or len(secret) < WEBHOOK_SECRET_MIN_CHARS


def webhook_secret_refusal() -> Optional[str]:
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
        if opal_server_config.POLICY_REPO_WEBHOOK_SECRET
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
    """Stop a server whose webhook secret may not start it (see
    ``webhook_secret_refusal``), with an ERROR first.

    Raises:
        ValueError: the refusal.
    """
    refusal = webhook_secret_refusal()
    if refusal is not None:
        logger.error(refusal)
        raise ValueError(refusal)


def check_webhook_secret() -> None:
    """Stop the server when ``POST /webhook`` would start policy checks for git
    webhooks checked against no secret, or against one shorter than
    ``WEBHOOK_SECRET_MIN_CHARS``; log a WARNING instead with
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
    if not opal_server_config.POLICY_REPO_WEBHOOK_SECRET:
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
