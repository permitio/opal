from enum import Enum
from typing import Any

from cryptography.hazmat.primitives.asymmetric.types import (
    PrivateKeyTypes,
    PublicKeyTypes,
)
from jwt.algorithms import get_default_algorithms

# custom types
PrivateKey = PrivateKeyTypes
PublicKey = PublicKeyTypes
JWTClaims = dict[str, Any]


class EncryptionKeyFormat(str, Enum):  # noqa: UP042  # confi prints values with str() (confi.py:714)
    """Represent the supported formats for storing encryption keys.

    - PEM (https://en.wikipedia.org/wiki/Privacy-Enhanced_Mail)
    - SSH (RFC4716) or short format (RFC4253, section-6.6, explained here: https://coolaj86.com/articles/the-ssh-public-key-format/)
    - DER (https://en.wikipedia.org/wiki/X.690#DER_encoding)
    """

    pem = "pem"
    ssh = "ssh"
    der = "der"


# dynamic enum because pyjwt does not define one
# see: https://pyjwt.readthedocs.io/en/stable/algorithms.html for possible values
JWTAlgorithm = Enum("JWTAlgorithm", [(k, k) for k in get_default_algorithms()])
