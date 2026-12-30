from opal_common.authentication.deps import JWTAuthenticator  # noqa: TC002  # inspect.signature evaluates signatures at runtime
from opal_common.authentication.types import JWTClaims  # noqa: TC002  # inspect.signature evaluates signatures at runtime
from opal_common.authentication.verifier import Unauthorized
from opal_common.schemas.data import DataUpdate  # noqa: TC002  # inspect.signature evaluates signatures at runtime
from opal_common.schemas.security import PeerType


def require_peer_type(
    authenticator: JWTAuthenticator, claims: JWTClaims, required_type: PeerType
) -> None:
    """Require the token's ``peer_type`` claim to be ``required_type``.

    With authentication off nothing is checked.

    Raises:
        Unauthorized: the claim is missing, not a peer type, or another peer type.
    """
    if not authenticator.enabled:
        return

    peer_type = claims.get("peer_type", None)
    if peer_type is None:
        raise Unauthorized(description="Missing 'peer_type' claim for OPAL jwt token")
    try:
        peer = PeerType(peer_type)
    except ValueError as err:
        raise Unauthorized(
            description=f"Invalid 'peer_type' claim for OPAL jwt token: {peer_type}"
        ) from err

    if peer != required_type:
        raise Unauthorized(
            description=f"Incorrect 'peer_type' claim for OPAL jwt token: {peer!s}, "
            f"expected: {required_type!s}"
        )


def is_unscoped_datasource(claims: JWTClaims) -> bool:
    """Whether ``claims`` are a ``datasource`` token's without an ``allowed_scopes`` claim.

    The only token not held to some scopes or to a client's rights.
    """
    peer_type: object = claims.get("peer_type")
    return peer_type == PeerType.datasource and "allowed_scopes" not in claims


def require_unscoped_datasource(authenticator: JWTAuthenticator, claims: JWTClaims) -> None:
    """Require a ``datasource`` token without an ``allowed_scopes`` claim.

    For routes that show every scope's clients or the server's own
    state, or that decide which tokens a scope takes: a datasource token
    held to some scopes is refused them, as any other token is. With
    authentication off nothing is checked, as in ``require_peer_type``.

    Raises:
        Unauthorized: the token is not a datasource token, or it carries an
            ``allowed_scopes`` claim.
    """
    require_peer_type(authenticator, claims, PeerType.datasource)
    if authenticator.enabled and "allowed_scopes" in claims:
        raise Unauthorized(
            description=(
                "A datasource token with an 'allowed_scopes' claim may not use "
                "this route: it is not limited to the scopes of a token"
            )
        )


def restrict_optional_topics_to_publish(
    authenticator: JWTAuthenticator, claims: JWTClaims, update: DataUpdate
) -> None:
    """Refuse an update with topics the token's ``permitted_topics`` claim does not list.

    Nothing is checked with authentication off or without that claim.

    Raises:
        Unauthorized: an entry of ``update`` has a topic the claim does not
            list, or the claim is not a list of topics.
    """
    if not authenticator.enabled:
        return

    if "permitted_topics" not in claims:
        return

    permitted = claims["permitted_topics"]
    if not isinstance(permitted, list) or not all(isinstance(topic, str) for topic in permitted):
        raise Unauthorized(description="The token's 'permitted_topics' claim is not a list")

    for entry in update.entries:
        unauthorized_topics = set(entry.topics).difference(permitted)
        if unauthorized_topics:
            raise Unauthorized(description=f"Invalid 'topics' to publish {unauthorized_topics}")
