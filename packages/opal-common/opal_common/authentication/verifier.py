from typing import Iterable, Optional
from uuid import UUID

import jwt
from fastapi import HTTPException, status
from jwt.algorithms import Algorithm, get_default_algorithms
from jwt.api_jwk import PyJWK
from opal_common.authentication.types import JWTAlgorithm, JWTClaims, PublicKey
from opal_common.logger import logger


class Unauthorized(HTTPException):
    """HTTP 401 Unauthorized exception."""

    def __init__(self, description="Bearer token is not valid!", **kwargs):
        super().__init__(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"error": description, **kwargs},
            headers={"WWW-Authenticate": "Bearer"},
        )


def _to_jwk(public_key: PublicKey, algorithm: str) -> str:
    """``public_key`` as JWK json, for tokens signed with ``algorithm``."""
    jwt_algorithm: Optional[Algorithm] = get_default_algorithms().get(algorithm)
    if jwt_algorithm is None:
        raise ValueError(f"invalid jwt algorithm: {algorithm}")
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
        raise ValueError(
            "The public key (OPAL_AUTH_PUBLIC_KEY) cannot verify tokens signed "
            f"with {algorithm} (OPAL_AUTH_JWT_ALGORITHM): {err!r}. Set a "
            "public key and an algorithm of the same type."
        ) from err


def public_key_problem(
    public_key: Optional[PublicKey], algorithm: JWTAlgorithm
) -> Optional[str]:
    """Why ``public_key`` cannot verify tokens signed with ``algorithm``, as
    ``JWTVerifier`` refuses it, without its ERROR; None without a key, which
    turns verification off, or when it can."""
    if public_key is None:
        return None
    try:
        _public_jwk(public_key, algorithm.value)
    except ValueError as err:
        return str(err)
    return None


def _token_id(value: str) -> str:
    """``value`` as revoked token ids are compared: a UUID as its 32 lower-case
    hex digits, however it is written (``POST /token`` writes ``sub`` that way
    and reports the id hyphenated), anything else as it is."""
    try:
        return UUID(value).hex
    except ValueError:
        return value


class JWTVerifier:
    """Given a cryptographic public key, can verify jwt tokens."""

    def __init__(
        self,
        public_key: Optional[PublicKey],
        algorithm: JWTAlgorithm,
        audience: str,
        issuer: str,
        require_exp: bool = False,
        revoked_token_ids: Iterable[str] = (),
    ):
        """Inits the signer if and only if the keys provided to __init__ were
        generate together are are valid. otherwise will throw.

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
        """
        self._public_key = public_key
        self._algorithm: str = algorithm.value
        self._audience = audience
        self._issuer = issuer
        self._require_exp = require_exp
        self._revoked_token_ids = frozenset(
            _token_id(token_id) for token_id in revoked_token_ids
        )
        self._enabled = True
        self._verify_public_key()

    def _verify_public_key(self):
        """Checks that the public key can verify tokens of the JWT algorithm.

        Without a public key, verification is turned off.

        Raises:
            ValueError: the public key is set but cannot verify tokens of
                the JWT algorithm.
        """
        if self._public_key is None:
            self._disable()
            return
        try:
            self._jwk: PyJWK = _public_jwk(self._public_key, self._algorithm)
        except ValueError as err:
            logger.error(str(err))
            raise

    def get_jwk(self) -> str:
        """Returns the jwk json contents."""
        return _to_jwk(self._public_key, self._algorithm)

    def _disable(self):
        self._enabled = False

    @property
    def enabled(self):
        """Whether or not the verifier has valid cryptographic keys."""
        return self._enabled

    @property
    def requires_exp(self) -> bool:
        """Whether a token without an exp claim is refused."""
        return self._require_exp

    def verify(self, token: str) -> JWTClaims:
        """Verifies a JWT token is valid.

        if valid returns dict with jwt claims, otherwise throws.
        """
        try:
            claims = jwt.decode(
                token,
                self._public_key,
                algorithms=[self._algorithm],
                audience=self._audience,
                issuer=self._issuer,
                options={"require": ["exp"]} if self._require_exp else None,
            )
        # The 401 body must not echo the presented token back: clients log it.
        except jwt.ExpiredSignatureError:
            raise Unauthorized(description="Access token is expired")
        except jwt.MissingRequiredClaimError as err:
            if err.claim == "exp":
                raise Unauthorized(description="Access token has no exp claim")
            raise Unauthorized(description="Unknown JWT error")
        except jwt.InvalidAudienceError:
            raise Unauthorized(
                description="Invalid access token: invalid audience claim"
            )
        except jwt.InvalidIssuerError:
            raise Unauthorized(description="Invalid access token: invalid issuer claim")
        except jwt.DecodeError:
            raise Unauthorized(description="Could not decode access token")
        except Exception:
            raise Unauthorized(description="Unknown JWT error")
        if self._is_revoked(claims):
            raise Unauthorized(description="Access token is revoked")
        return claims

    def _is_revoked(self, claims: JWTClaims) -> bool:
        """Whether the token's jti or sub is one of the revoked token ids."""
        for claim in ("jti", "sub"):
            value = claims.get(claim)
            if isinstance(value, str) and _token_id(value) in self._revoked_token_ids:
                return True
        return False
