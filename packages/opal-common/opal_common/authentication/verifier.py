from collections.abc import Callable, Iterable  # noqa: TC003  # inspect.signature evaluates signatures at runtime
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID

import jwt
from fastapi import HTTPException, status
from jwt.algorithms import Algorithm, get_default_algorithms
from jwt.api_jwk import PyJWK
from opal_common.authentication.key_set import (
    KID_TAG_UNKNOWN,
    SIGNING_KID_SETTING,
    VERIFICATION_KEYS_SETTING,
    KeySet,
    VerificationKey,
    build_key_set,
)
from opal_common.authentication.types import JWTAlgorithm, JWTClaims, PublicKey  # noqa: TC002  # inspect.signature evaluates signatures at runtime
from opal_common.logger import logger
from opal_common.monitoring import metrics

if TYPE_CHECKING:
    from jwt.algorithms import AllowedPublicKeys

#: One count per token verified, tagged with its ``result`` (``ok``,
#: ``expired``, ``revoked``, ``before_cutoff``, ``unknown_kid``, ``invalid``)
#: and its ``kid``: a configured key id, ``none`` (the token has none) or
#: ``unknown``.
VERIFIED_METRIC = "opal_server.auth.verified"


class Unauthorized(HTTPException):
    """HTTP 401 Unauthorized exception."""

    def __init__(self, description: str = "Bearer token is not valid!", **kwargs: Any) -> None:
        super().__init__(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"error": description, **kwargs},
            headers={"WWW-Authenticate": "Bearer"},
        )


def _to_jwk(public_key: PublicKey, algorithm: str) -> str:
    """``public_key`` as JWK json, for tokens signed with ``algorithm``."""
    jwt_algorithm: Algorithm | None = get_default_algorithms().get(algorithm)
    if jwt_algorithm is None:
        msg = f"invalid jwt algorithm: {algorithm}"
        raise ValueError(msg)
    return jwt_algorithm.to_jwk(public_key)


def _public_jwk(public_key: PublicKey, algorithm: str) -> PyJWK:
    """``public_key`` as the JWK that verifies tokens signed with ``algorithm``.

    Raises:
        ValueError: the key cannot verify such tokens; the message names
            OPAL_AUTH_PUBLIC_KEY and OPAL_AUTH_JWT_ALGORITHM.
    """
    try:
        return PyJWK.from_json(_to_jwk(public_key, algorithm), algorithm=algorithm)
    except Exception as err:
        msg = (
            "The public key (OPAL_AUTH_PUBLIC_KEY) cannot verify tokens signed "
            f"with {algorithm} (OPAL_AUTH_JWT_ALGORITHM): {err!r}. Set a "
            "public key and an algorithm of the same type."
        )
        raise ValueError(msg) from err


def public_key_problem(public_key: PublicKey | None, algorithm: JWTAlgorithm) -> str | None:
    """Why ``public_key`` cannot verify tokens signed with ``algorithm``.

    As ``JWTVerifier`` refuses it, without its ERROR; None without a key, which
    turns verification off, or when it can.
    """
    if public_key is None:
        return None
    try:
        _public_jwk(public_key, algorithm.value)
    except ValueError as err:
        return str(err)
    return None


def _key_set(
    public_key: PublicKey | None,
    algorithm: str,
    signing_kid: str | None,
    verification_keys: str | None,
) -> KeySet | None:
    """The key set that picks a token's key by its kid.

    None without ``public_key``, which turns verification off.

    Raises:
        ValueError: the refusal, which names the setting at fault; also when
            either key setting is set without ``public_key``.
    """
    if public_key is None:
        if (signing_kid is not None and signing_kid != "") or (
            verification_keys is not None and verification_keys != ""
        ):
            msg = (
                f"{SIGNING_KID_SETTING} or {VERIFICATION_KEYS_SETTING} is set, "
                "but OPAL_AUTH_PUBLIC_KEY is not, so no token is verified. Set "
                "OPAL_AUTH_PUBLIC_KEY, or unset both."
            )
            raise ValueError(msg)
        return None
    return build_key_set(public_key, algorithm, signing_kid, verification_keys)


def key_set_problem(
    public_key: PublicKey | None,
    algorithm: JWTAlgorithm,
    signing_kid: str | None,
    verification_keys: str | None,
) -> str | None:
    """Why ``signing_kid`` or ``verification_keys`` cannot start a verifier.

    ``signing_kid`` is OPAL_AUTH_SIGNING_KID and ``verification_keys``
    OPAL_AUTH_VERIFICATION_KEYS. As ``JWTVerifier`` refuses them, without its
    ERROR; None when they can.
    """
    try:
        _key_set(public_key, algorithm.value, signing_kid, verification_keys)
    except ValueError as err:
        return str(err)
    return None


class _UnknownKeyIdError(Exception):
    """The token's kid is not one of the configured key ids."""


def _verification_key(key_set: KeySet, kid: object) -> VerificationKey:
    """The key that checks a token whose header has ``kid``.

    Raises:
        _UnknownKeyIdError: no key may check it.
    """
    key = key_set.key_for(kid)
    if key is None:
        raise _UnknownKeyIdError
    return key


#: The count's result and the 401's description for each error a token is
#: refused with, by the error's type; the first type the error is wins.
_REFUSALS: tuple[tuple[type[Exception], str, str], ...] = (
    (jwt.ExpiredSignatureError, "expired", "Access token is expired"),
    (_UnknownKeyIdError, "unknown_kid", "Access token names an unknown key id"),
    (jwt.InvalidAudienceError, "invalid", "Invalid access token: invalid audience claim"),
    (jwt.InvalidIssuerError, "invalid", "Invalid access token: invalid issuer claim"),
    (jwt.DecodeError, "invalid", "Could not decode access token"),
)


def _refusal(err: Exception) -> tuple[str, str]:
    """The count's result and the 401's description for a token ``err`` refused.

    The description never repeats the token: clients log it.
    """
    if isinstance(err, jwt.MissingRequiredClaimError) and err.claim == "exp":
        return "invalid", "Access token has no exp claim"
    for error_type, result, description in _REFUSALS:
        if isinstance(err, error_type):
            return result, description
    return "invalid", "Unknown JWT error"


def _token_id(value: str) -> str:
    """``value`` as revoked token ids are compared.

    A UUID as its 32 lower-case hex digits, however it is written (``POST
    /token`` writes ``sub`` that way and reports the id hyphenated), anything
    else as it is.
    """
    try:
        return UUID(value).hex
    except ValueError:
        return value


class JWTVerifier:
    """Given a cryptographic public key, can verify jwt tokens."""

    def __init__(
        self,
        public_key: PublicKey | None,
        algorithm: JWTAlgorithm,
        audience: str,
        issuer: str,
        *,
        require_exp: bool = False,
        revoked_token_ids: Iterable[str] = (),
        signing_kid: str | None = None,
        verification_keys: str | None = None,
    ) -> None:
        """Inits the signer if and only if the keys provided to __init__ are valid.

        The keys must be generated together; otherwise will throw.

        JWT verifier can be initialized without a public key (None)
        in which case verifier.enabled == False and jwt verification is turned off.

        This allows opal to run both in secure mode (with jwt-based authentication)
        and in insecure mode (intended for development environments and running locally).

        Args:
            public_key (PublicKey): a valid public key or None
            algorithm (JWTAlgorithm): the jwt algorithm to use
                (possible values: https://pyjwt.readthedocs.io/en/stable/algorithms.html)
            audience (string): the value for the aud claim: https://tools.ietf.org/html/rfc7519#section-4.1.3
            issuer (string): the value for the iss claim: https://tools.ietf.org/html/rfc7519#section-4.1.1
            require_exp (bool): refuse a token without an exp claim, which
                never expires; by default such a token is accepted.
            revoked_token_ids (Iterable[str]): refuse a token whose jti or sub
                claim is one of these; by default none is refused. An id that is
                a UUID matches it in any form (hyphenated or 32 hex digits, either
                case); any other id matches exactly.
            signing_kid (str): the key id of ``public_key``
                (OPAL_AUTH_SIGNING_KID), which a token checked with it may
                carry; by default it has none.
            verification_keys (str): a JWKS document of further public keys
                (OPAL_AUTH_VERIFICATION_KEYS), each with its ``kid`` and its
                one ``alg``. With this or ``signing_kid`` set, a token with a
                kid is checked with that kid's key and algorithm only, an
                unknown kid is refused, and a token without one is checked
                with ``public_key``. With neither, a kid is ignored.

        Raises:
            ValueError: ``public_key`` cannot verify ``algorithm``, a key of
                ``verification_keys`` cannot be used, two keys share a kid, or
                either key setting is set without ``public_key``.
        """
        self._public_key = public_key
        self._algorithm: str = algorithm.value
        self._audience = audience
        self._issuer = issuer
        self._require_exp = require_exp
        self._revoked_token_ids = frozenset(_token_id(token_id) for token_id in revoked_token_ids)
        self._cutoff_check: Callable[[JWTClaims], bool] | None = None
        self._enabled = True
        self._key_set: KeySet | None = None
        self._verify_public_key()
        self._build_key_set(signing_kid, verification_keys)

    def _verify_public_key(self) -> None:
        """Checks that the public key can verify tokens of the JWT algorithm.

        Without a public key, verification is turned off. An RSA key shorter
        than 2048 bits still verifies tokens, so that a deployment that
        started with one keeps starting, with a WARNING.

        Raises:
            ValueError: the public key is set but cannot verify tokens of
                the JWT algorithm.
        """
        if self._public_key is None:
            self._disable()
            return
        try:
            _public_jwk(self._public_key, self._algorithm)
        except ValueError as err:
            # A refused setting: its message says it all, without a traceback.
            logger.error(str(err))  # noqa: TRY400
            raise
        too_short = get_default_algorithms()[self._algorithm].check_key_length(self._public_key)
        if too_short is not None:
            logger.warning(
                "OPAL_AUTH_PUBLIC_KEY is too short to verify tokens safely: "
                "{too_short} Tokens are still verified with it; replace the key "
                "pair with an RSA key pair of 2048 bits or more.",
                too_short=too_short,
            )

    def _build_key_set(self, signing_kid: str | None, verification_keys: str | None) -> None:
        """Builds the key set that picks a token's key by its kid.

        Raises:
            ValueError: the refusal, also logged at ERROR.
        """
        try:
            self._key_set = _key_set(
                self._public_key, self._algorithm, signing_kid, verification_keys
            )
        except ValueError as err:
            # A refused setting: its message says it all, without a traceback.
            logger.error(str(err))  # noqa: TRY400
            raise

    def get_jwks(self) -> dict[str, list[dict[str, Any]]]:
        """The JSON Web Key Set of every public key that verifies tokens.

        OPAL_AUTH_PUBLIC_KEY first, with its kid and alg when
        OPAL_AUTH_SIGNING_KID is set, then each further key with its kid and
        alg. No keys with verification off.
        """
        if self._key_set is None:
            return {"keys": []}
        return self._key_set.jwks()

    @property
    def signing_kid(self) -> str | None:
        """The key id signed tokens carry (OPAL_AUTH_SIGNING_KID), if any."""
        if self._key_set is None:
            return None
        return self._key_set.signing_kid

    def _disable(self) -> None:
        self._enabled = False

    @property
    def enabled(self) -> bool:
        """Whether or not the verifier has valid cryptographic keys."""
        return self._enabled

    @property
    def requires_exp(self) -> bool:
        """Whether a token without an exp claim is refused."""
        return self._require_exp

    def verify(self, token: str) -> JWTClaims:
        """Verifies a JWT token is valid.

        if valid returns dict with jwt claims, otherwise throws.
        Each call is counted once (``VERIFIED_METRIC``).
        """
        if self._key_set is None:
            raise Unauthorized(description="Token verification is off")
        kid_tag = KID_TAG_UNKNOWN
        try:
            kid = jwt.get_unverified_header(token).get("kid")
            kid_tag = self._key_set.kid_tag(kid)
            key = _verification_key(self._key_set, kid)
            claims = jwt.decode(
                token,
                # The key set's keys passed jwt's own key checks when it was built.
                cast("AllowedPublicKeys", key.key),
                algorithms=[key.algorithm],
                audience=self._audience,
                issuer=self._issuer,
                options={"require": ["exp"]} if self._require_exp else None,
            )
        except Exception as err:
            result, description = _refusal(err)
            self._count(result, kid_tag)
            raise Unauthorized(description=description) from err
        if self._is_revoked(claims):
            self._count("revoked", kid_tag)
            raise Unauthorized(description="Access token is revoked")
        if self.is_before_cutoff(claims):
            self._count("before_cutoff", kid_tag)
            raise Unauthorized(description="Access token was issued before its scope's cutoff")
        self._count("ok", kid_tag)
        return claims

    def set_cutoff_check(self, check: Callable[[JWTClaims], bool]) -> None:
        """Refuse from now on every token for whose claims ``check`` answers True.

        Without one, no token is refused for when it was issued.

        Args:
            check: Told the claims of each token that is otherwise accepted, on whichever
                thread verifies it; whether the token was issued before a cutoff that
                applies to it.
        """
        self._cutoff_check = check

    def is_before_cutoff(self, claims: JWTClaims) -> bool:
        """Whether the check of ``set_cutoff_check`` refuses a token with ``claims`` now.

        For a token that was accepted before, whose connection is still open. False without
        a check.
        """
        return self._cutoff_check is not None and self._cutoff_check(claims)

    @staticmethod
    def _count(result: str, kid_tag: str) -> None:
        metrics.increment(VERIFIED_METRIC, tags={"result": result, "kid": kid_tag})

    def _is_revoked(self, claims: JWTClaims) -> bool:
        """Whether the token's jti or sub is one of the revoked token ids."""
        for claim in ("jti", "sub"):
            value = claims.get(claim)
            if isinstance(value, str) and _token_id(value) in self._revoked_token_ids:
                return True
        return False
