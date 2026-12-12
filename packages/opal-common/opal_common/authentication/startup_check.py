"""Whether opal-server or opal-client may start with the authentication
settings it has.

Without ``OPAL_AUTH_PUBLIC_KEY`` authentication is off: every route takes
requests without a token. Neither starts that way unless
``OPAL_AUTH_DISABLED`` turns authentication off on purpose, and neither
starts with that setting and a public key, since the two contradict. Nor
does either start with a public key that cannot verify tokens signed with
``OPAL_AUTH_JWT_ALGORITHM``, or with ``OPAL_AUTH_SIGNING_KID`` or
``OPAL_AUTH_VERIFICATION_KEYS`` set to what its verifier refuses.
"""

from typing import Optional

from opal_common.authentication.verifier import key_set_problem, public_key_problem
from opal_common.config import opal_common_config
from opal_common.start_refusal import refuse_to_start

#: The settings that turn authentication on, as the refusal names them.
SERVER_KEY_SETTINGS = "OPAL_AUTH_PRIVATE_KEY and OPAL_AUTH_PUBLIC_KEY"
CLIENT_KEY_SETTINGS = "OPAL_AUTH_PUBLIC_KEY (the OPAL server's public key)"


def auth_settings_refusal(key_settings: str) -> Optional[str]:
    """Why the authentication settings may not start a server or a client.

    Args:
        key_settings: the settings that turn authentication on for the
            caller, ``SERVER_KEY_SETTINGS`` or ``CLIENT_KEY_SETTINGS``.

    Returns:
        The refusal, which names the ways out, or None when the settings
        agree: a public key without ``OPAL_AUTH_DISABLED``, or
        ``OPAL_AUTH_DISABLED`` without a public key.
    """
    has_public_key = opal_common_config.AUTH_PUBLIC_KEY is not None
    if opal_common_config.AUTH_DISABLED and has_public_key:
        return (
            "Cannot start: OPAL_AUTH_DISABLED=true turns authentication off, but "
            "OPAL_AUTH_PUBLIC_KEY is set. Unset OPAL_AUTH_DISABLED to require "
            f"tokens, or unset {key_settings} to run without authentication."
        )
    if not opal_common_config.AUTH_DISABLED and not has_public_key:
        return (
            "Cannot start: OPAL_AUTH_PUBLIC_KEY is not set, so anyone who can reach "
            f"the API could use it without a token. Set {key_settings} to require "
            "tokens, or set OPAL_AUTH_DISABLED=true to run without authentication, "
            "for local use only."
        )
    return None


def refuse_to_start_on_auth_settings(key_settings: str) -> None:
    """Stop a server or a client whose authentication settings may not start
    it (see ``auth_settings_refusal``), with an ERROR first.

    Raises:
        StartRefused: the refusal.
    """
    refusal = auth_settings_refusal(key_settings)
    if refusal is not None:
        refuse_to_start(refusal)


def public_key_refusal() -> Optional[str]:
    """Why the keys that verify tokens may not start a server or a client:
    ``OPAL_AUTH_PUBLIC_KEY`` cannot verify tokens signed with
    ``OPAL_AUTH_JWT_ALGORITHM``, or ``OPAL_AUTH_SIGNING_KID`` or
    ``OPAL_AUTH_VERIFICATION_KEYS`` is one a worker's verifier would refuse.
    ``opal-server run``, ``opal-client run`` and the scope preload ask before
    a worker exists.

    Returns:
        The verifier's refusal, which names the settings at fault, or None
        when the verifier takes them.
    """
    public_key = opal_common_config.AUTH_PUBLIC_KEY
    algorithm = opal_common_config.AUTH_JWT_ALGORITHM
    return public_key_problem(public_key, algorithm) or key_set_problem(
        public_key,
        algorithm,
        opal_common_config.AUTH_SIGNING_KID,
        opal_common_config.AUTH_VERIFICATION_KEYS,
    )


def refuse_to_start_on_public_key() -> None:
    """Stop a server or a client whose keys its verifier would refuse (see
    ``public_key_refusal``), with an ERROR first.

    Raises:
        StartRefused: the refusal.
    """
    refusal = public_key_refusal()
    if refusal is not None:
        refuse_to_start(refusal)
