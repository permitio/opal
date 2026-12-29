"""The public keys that verify tokens, by key id (``kid``).

``OPAL_AUTH_PUBLIC_KEY`` verifies tokens signed with
``OPAL_AUTH_JWT_ALGORITHM``. ``OPAL_AUTH_SIGNING_KID`` names that key's key
id, and ``OPAL_AUTH_VERIFICATION_KEYS`` (a JWKS document) adds further public
keys, each with its key id and its one algorithm. With either set, a token
with a kid is checked with the key of that kid only, and a token without one
with ``OPAL_AUTH_PUBLIC_KEY`` only. With neither set, every token is checked
with ``OPAL_AUTH_PUBLIC_KEY`` and a kid in it is ignored.
"""

import json
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from cryptography.hazmat.primitives.asymmetric.types import PrivateKeyTypes
from jwt.algorithms import get_default_algorithms, requires_cryptography
from jwt.api_jwk import PyJWK
from opal_common.authentication.types import JWTAlgorithm, PublicKey

if TYPE_CHECKING:
    from collections.abc import Mapping

SIGNING_KID_SETTING = "OPAL_AUTH_SIGNING_KID"
VERIFICATION_KEYS_SETTING = "OPAL_AUTH_VERIFICATION_KEYS"

#: The algorithms a further key may name: the asymmetric ones
#: OPAL_AUTH_JWT_ALGORITHM accepts. Never HMAC, never ``none``.
ASYMMETRIC_ALGORITHMS = frozenset(
    algorithm.value for algorithm in JWTAlgorithm if algorithm.value in requires_cryptography
)

#: The ``kid`` tag of a count for a token without a kid.
KID_TAG_NONE = "none"
#: The ``kid`` tag of a count for a token whose kid is not a configured one:
#: a token cannot make new tag values.
KID_TAG_UNKNOWN = "unknown"


@dataclass(frozen=True)
class VerificationKey:
    """A public key, and the one algorithm a token checked with it may name."""

    key: PublicKey
    algorithm: str
    kid: str | None

    def to_jwk(self) -> dict[str, Any]:
        """The key as a public JWK, with ``kid`` and ``alg`` when it has a kid."""
        jwk: dict[str, Any] = json.loads(get_default_algorithms()[self.algorithm].to_jwk(self.key))
        if self.kid is not None:
            jwk["kid"] = self.kid
            jwk["alg"] = self.algorithm
        return jwk


class KeySet:
    """The key that verifies a token, by its kid."""

    def __init__(
        self,
        public_key: VerificationKey,
        further_keys: tuple[VerificationKey, ...] = (),
    ) -> None:
        """Builds the key set of OPAL_AUTH_PUBLIC_KEY and the further keys.

        Args:
            public_key: OPAL_AUTH_PUBLIC_KEY, with OPAL_AUTH_SIGNING_KID as its
                kid when that is set.
            further_keys: the keys of OPAL_AUTH_VERIFICATION_KEYS, each with
                a kid of its own.

        Raises:
            ValueError: two keys have the same kid.
        """
        self._public_key = public_key
        self._keys = (public_key, *further_keys)
        by_kid: dict[str, VerificationKey] = {}
        for key in self._keys:
            if key.kid is None:
                continue
            if key.kid in by_kid:
                raise ValueError(_repeated_kid_refusal(key.kid, public_key.kid))
            by_kid[key.kid] = key
        self._by_kid: Mapping[str, VerificationKey] = MappingProxyType(by_kid)

    @property
    def by_kid(self) -> bool:
        """Whether a token's kid picks the key that checks it."""
        return bool(self._by_kid)

    @property
    def signing_kid(self) -> str | None:
        """The kid of OPAL_AUTH_PUBLIC_KEY, which signed tokens carry."""
        return self._public_key.kid

    def key_for(self, kid: object) -> VerificationKey | None:
        """The key that checks a token whose header has ``kid``; None when no key may check it.

        ``kid`` is None when the header has none.
        """
        if not self.by_kid or kid is None:
            return self._public_key
        if isinstance(kid, str):
            return self._by_kid.get(kid)
        return None

    def kid_tag(self, kid: object) -> str:
        """``kid`` as a count's tag.

        A configured kid as it is, otherwise ``none`` or ``unknown``.
        """
        if kid is None:
            return KID_TAG_NONE
        if isinstance(kid, str) and kid in self._by_kid:
            return kid
        return KID_TAG_UNKNOWN

    def jwks(self) -> dict[str, list[dict[str, Any]]]:
        """Every key as a public JWK, OPAL_AUTH_PUBLIC_KEY's first."""
        return {"keys": [key.to_jwk() for key in self._keys]}


def build_key_set(
    public_key: PublicKey,
    algorithm: str,
    signing_kid: str | None,
    verification_keys: str | None,
) -> KeySet:
    """The key set of the settings; an empty setting is an unset one.

    Args:
        public_key: OPAL_AUTH_PUBLIC_KEY, which can verify ``algorithm``.
        algorithm: OPAL_AUTH_JWT_ALGORITHM.
        signing_kid: OPAL_AUTH_SIGNING_KID.
        verification_keys: OPAL_AUTH_VERIFICATION_KEYS, a JWKS document.

    Raises:
        ValueError: a refusal that names the setting at fault.
    """
    signing_key = VerificationKey(public_key, algorithm, signing_kid or None)
    further_keys: tuple[VerificationKey, ...] = ()
    if verification_keys is not None and verification_keys != "":
        further_keys = tuple(
            _further_key(jwk, index) for index, jwk in enumerate(_jwks_keys(verification_keys))
        )
    return KeySet(signing_key, further_keys)


def _jwks_keys(document: str) -> list[Any]:
    try:
        jwks = json.loads(document)
    except json.JSONDecodeError as err:
        msg = (
            f"{VERIFICATION_KEYS_SETTING} is not JSON ({err.msg}, at character "
            f'{err.pos}). Set it to a JWKS document: {{"keys": [...]}}.'
        )
        raise ValueError(msg) from None
    if not isinstance(jwks, dict) or not isinstance(jwks.get("keys"), list):
        msg = (
            f"{VERIFICATION_KEYS_SETTING} is not a JWKS document. Set it to a JSON "
            'object whose "keys" is a list of public keys: {"keys": [...]}.'
        )
        raise ValueError(msg)  # noqa: TRY004  # the setting's refusal is a ValueError
    return jwks["keys"]


def _further_key(jwk: object, index: int) -> VerificationKey:
    """Key number ``index`` of OPAL_AUTH_VERIFICATION_KEYS.

    The refusal never repeats the key's values: they may be secret.
    """
    where = f"{VERIFICATION_KEYS_SETTING}: key {index}"
    if not isinstance(jwk, dict):
        msg = f"{where} is not an object. Give each key as a JWK object."
        raise ValueError(msg)  # noqa: TRY004  # the setting's refusal is a ValueError
    kid = jwk.get("kid")
    if not isinstance(kid, str) or not kid:
        msg = (
            f"{where} has no kid, or one that is not a non-empty string. Give each "
            "key the key id (kid) that tokens signed with it carry."
        )
        raise ValueError(msg)
    where = f"{VERIFICATION_KEYS_SETTING}: key {kid!r}"
    if jwk.get("kty") == "oct":
        msg = (
            f"{where} is a symmetric key (kty oct). Give public keys only: anyone "
            "who can verify with a symmetric key can sign with it."
        )
        raise ValueError(msg)
    algorithm = jwk.get("alg")
    if not isinstance(algorithm, str) or not algorithm:
        msg = (
            f"{where} has no alg. Give each key the one algorithm tokens signed "
            f"with it name, one of {_allowed()}."
        )
        raise ValueError(msg)
    if algorithm not in ASYMMETRIC_ALGORITHMS:
        msg = (
            f"{where} names alg {algorithm!r}, which is not an asymmetric "
            f"algorithm OPAL_AUTH_JWT_ALGORITHM allows. Use one of {_allowed()}."
        )
        raise ValueError(msg)
    try:
        parsed = PyJWK.from_dict(jwk)
    except Exception as err:  # noqa: BLE001  # any failure is the refusal; from None keeps key values out
        msg = (
            f"{where} cannot be read as a {algorithm} key ({type(err).__name__}). "
            "Check its kty, crv and alg."
        )
        raise ValueError(msg) from None
    if isinstance(parsed.key, PrivateKeyTypes):
        msg = (
            f"{where} holds a private key. Give its public key only: the JWKS "
            "route lists every key here."
        )
        raise ValueError(msg)  # noqa: TRY004  # the setting's refusal is a ValueError
    jwt_algorithm = get_default_algorithms()[algorithm]
    try:
        jwt_algorithm.prepare_key(parsed.key)
    except Exception as err:  # noqa: BLE001  # any failure is the refusal; from None keeps the key out
        msg = (
            f"{where} cannot verify tokens signed with {algorithm}: {err}. Give "
            "the key the algorithm of its type and curve."
        )
        raise ValueError(msg) from None
    too_short = jwt_algorithm.check_key_length(parsed.key)
    if too_short is not None:
        msg = (
            f"{where} is too short to verify tokens safely: {too_short} Give an "
            "RSA key of 2048 bits or more."
        )
        raise ValueError(msg)
    return VerificationKey(parsed.key, algorithm, kid)


def _allowed() -> str:
    """The algorithms a further key may name, for a refusal."""
    return ", ".join(sorted(ASYMMETRIC_ALGORITHMS))


def _repeated_kid_refusal(kid: str, signing_kid: str | None) -> str:
    """The refusal of a second key with ``kid``."""
    if kid == signing_kid:
        return (
            f"{VERIFICATION_KEYS_SETTING} has a key with kid {kid!r}, the kid "
            f"{SIGNING_KID_SETTING} gives OPAL_AUTH_PUBLIC_KEY. Give each key a "
            "kid of its own."
        )
    return (
        f"{VERIFICATION_KEYS_SETTING} has two keys with kid {kid!r}. Give each "
        "key a kid of its own."
    )
