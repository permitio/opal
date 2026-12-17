from collections.abc import Iterable  # noqa: TC003  # inspect.signature evaluates signatures at runtime
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import jwt
from opal_common.authentication.types import JWTAlgorithm, PrivateKey, PublicKey  # noqa: TC002  # inspect.signature evaluates signatures at runtime
from opal_common.authentication.verifier import JWTVerifier
from opal_common.logger import logger
from opal_common.start_refusal import StartRefused


class InvalidJWTCryptoKeysException(StartRefused):
    """OPAL_AUTH_PRIVATE_KEY and OPAL_AUTH_PUBLIC_KEY are not one key pair.

    The signer logged the refusal at ERROR.
    """


def key_pair_problem(
    private_key: PrivateKey | None,
    public_key: PublicKey | None,
    algorithm: JWTAlgorithm,
) -> str | None:
    """Why ``private_key`` and ``public_key`` cannot sign and verify tokens together.

    ``private_key`` is OPAL_AUTH_PRIVATE_KEY and ``public_key``
    OPAL_AUTH_PUBLIC_KEY. As ``JWTSigner`` refuses them, without its ERROR.

    A token the private key signs with ``algorithm`` must verify with the
    public key. The refusal names both settings and never repeats a key.

    Returns:
        The refusal, or None when the keys are one key pair, or when neither
        is set, which turns signing and verification off.
    """
    if private_key is None and public_key is None:
        return None
    if private_key is None:
        return (
            "Cannot start: OPAL_AUTH_PUBLIC_KEY is set, but OPAL_AUTH_PRIVATE_KEY "
            "is not, so the server cannot sign tokens. Set OPAL_AUTH_PRIVATE_KEY "
            "to the private key of the public key's pair."
        )
    if public_key is None:
        return (
            "Cannot start: OPAL_AUTH_PRIVATE_KEY is set, but OPAL_AUTH_PUBLIC_KEY "
            "is not. Set OPAL_AUTH_PUBLIC_KEY to the public key of the private "
            "key's pair, or unset OPAL_AUTH_PRIVATE_KEY."
        )
    try:
        token = jwt.encode(
            {"some": "payload"},
            private_key,  # ty: ignore[invalid-argument-type]  # jwt refuses another key type: caught below
            algorithm=algorithm.value,
        )
        jwt.decode(
            token,
            public_key,  # ty: ignore[invalid-argument-type]  # jwt refuses another key type: caught below
            algorithms=[algorithm.value],
        )
    except (jwt.PyJWTError, TypeError, ValueError) as err:
        return (
            "Cannot start: OPAL_AUTH_PRIVATE_KEY and OPAL_AUTH_PUBLIC_KEY are not "
            f"one key pair: a token the private key signs with {algorithm.value} "
            "(OPAL_AUTH_JWT_ALGORITHM) does not verify with the public key "
            f"({type(err).__name__}: {err}). Set both from the same key pair."
        )
    return None


class JWTSigner(JWTVerifier):
    """Given cryptographic keys, signs and verifies jwt tokens."""

    def __init__(
        self,
        private_key: PrivateKey | None,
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

        JWT signer can be initialized with empty keys (None),
        in which case signer.enabled == False.

        This allows opal to run both in secure mode (which keys, requires jwt authentication)
        and in insecure mode (good for development and running locally).

        Args:
            private_key (PrivateKey): a valid private key or None
            public_key (PublicKey): a valid public key or None
            algorithm (JWTAlgorithm): the jwt algorithm to use
                (possible values: https://pyjwt.readthedocs.io/en/stable/algorithms.html)
            audience (string): the value for the aud claim: https://tools.ietf.org/html/rfc7519#section-4.1.3
            issuer (string): the value for the iss claim: https://tools.ietf.org/html/rfc7519#section-4.1.1
            require_exp (bool): refuse a token without an exp claim when
                verifying; by default such a token is accepted.
            revoked_token_ids (Iterable[str]): refuse a token whose jti or sub
                claim is one of these when verifying.
            signing_kid (str): the key id of the key pair
                (OPAL_AUTH_SIGNING_KID); signed tokens carry it as ``kid``.
                By default they carry none.
            verification_keys (str): a JWKS document of further public keys
                that verify tokens (OPAL_AUTH_VERIFICATION_KEYS); see
                ``JWTVerifier``.

        Raises:
            ValueError: ``JWTVerifier`` refuses the public key or the key
                settings.
            InvalidJWTCryptoKeysException: the keys are not one key pair, or
                one is set without the other (see ``key_pair_problem``).
        """
        super().__init__(
            public_key=public_key,
            algorithm=algorithm,
            audience=audience,
            issuer=issuer,
            require_exp=require_exp,
            revoked_token_ids=revoked_token_ids,
            signing_kid=signing_kid,
            verification_keys=verification_keys,
        )
        self._private_key = private_key
        self._verify_crypto_keys(algorithm)

    def _verify_crypto_keys(self, algorithm: JWTAlgorithm) -> None:
        """Checks that the private key signs tokens the public key verifies.

        Without either key, the verifier has turned verification off, and the
        signer is off with it.

        Raises:
            InvalidJWTCryptoKeysException: the keys are not one key pair, or
                one is set without the other; the refusal is logged at ERROR.
        """
        problem = key_pair_problem(self._private_key, self._public_key, algorithm)
        if problem is not None:
            logger.error(problem)
            raise InvalidJWTCryptoKeysException(problem)

    def sign(
        self,
        sub: UUID,
        token_lifetime: timedelta,
        custom_claims: dict[str, Any] = {},  # noqa: B006  # a public default; sign() only reads it
        jti: str | None = None,
    ) -> str:
        """Sign a token for ``sub`` that expires after ``token_lifetime``.

        The token has a ``jti`` of its own (a random hex string, unless
        ``jti`` gives one), which ``revoked_token_ids`` can name to refuse
        it. ``custom_claims`` are added last. Its header carries the signing
        kid when there is one.
        """
        issued_at = datetime.now(UTC)
        expire_at = issued_at + token_lifetime
        payload = {
            "iat": issued_at,
            "exp": expire_at,
            "aud": self._audience,
            "iss": self._issuer,
            "sub": sub.hex,
            "jti": jti if jti is not None else uuid4().hex,
        }
        if custom_claims:
            payload.update(custom_claims)

        headers: dict[str, Any] = {}
        if self.signing_kid is not None:
            headers = {"kid": self.signing_kid}
        return jwt.encode(
            payload,
            # key_pair_problem proved at init that jwt signs with it; None makes jwt raise.
            self._private_key,  # ty: ignore[invalid-argument-type]
            algorithm=self._algorithm,
            headers=headers,
        )
