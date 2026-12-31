"""Scope records sealed with OPAL_SCOPES_SECRETS_KEY.

A scope's record holds its git credentials, a password its URL may carry
and its data entries' fetch headers. With a key set, ScopeRepository
stores each record as one envelope, the JSON object

    {"v": 1, "kid": "<key id>", "nonce": "<base64>", "ct": "<base64>"}

where ``ct`` is the record's JSON sealed with AES-256-GCM under the key
``kid`` names, with 12 random bytes of nonce of its own, and with
``SCOPE_RECORD.prefix`` followed by the scope id as associated data: a record
copied under another scope's Redis key does not open. A value that is not
an envelope is a plain record, stored by an earlier release or by a server
without a key, and is read as it is.

The same keys seal other values, each kind of them with a prefix of its own
(SealedKind). Those are never stored plain: open_sealed refuses one that is.

A key is written ``<key id>:<base64 of 32 bytes>``. The server seals with
OPAL_SCOPES_SECRETS_KEY and opens with it and with
OPAL_SCOPES_SECRETS_OLD_KEYS.
"""

import base64
import json
import os
import re
from typing import TYPE_CHECKING, Any, NamedTuple

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from opal_server.config import opal_server_config

if TYPE_CHECKING:
    from collections.abc import Sequence

KEY_SETTING = "OPAL_SCOPES_SECRETS_KEY"
OLD_KEYS_SETTING = "OPAL_SCOPES_SECRETS_OLD_KEYS"

ENVELOPE_VERSION = 1
_ENVELOPE_FIELDS = frozenset({"v", "kid", "nonce", "ct"})
_KEY_BYTES = 32
_NONCE_BYTES = 12
# AES-GCM's tag: the shortest ciphertext there is.
_TAG_BYTES = 16
_KEY_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_KEY_ID_RULE = (
    "1 to 64 letters, digits, dots, underscores and dashes, starting with a letter or digit"
)
# A plain record is a Scope's JSON, whose first member is scope_id; an
# envelope's is "v". Only the first bytes are looked at, so telling them apart
# costs nothing next to parsing the record.
_ENVELOPE_START = re.compile(rb'\A\s*\{\s*"v"\s*:')

StoredValue = bytes | str


class SealedKind(NamedTuple):
    """What a value is sealed as: one sealed as another kind does not open as this one.

    Attributes:
        prefix: Goes before the id of the value's owner in the data the value is bound to.
        value: What an error calls the value.
        owner: What an error calls the one the value belongs to.
    """

    prefix: bytes
    value: str
    owner: str

    def bound_data(self, owner_id: str) -> bytes:
        """What a value of this kind that belongs to ``owner_id`` is bound to."""
        return self.prefix + owner_id.encode("utf-8")


SCOPE_RECORD = SealedKind(b"opal/scope-record/v1\x00", "record", "scope")


class ScopeRecordError(Exception):
    """A stored scope record this server cannot open, or that is not a scope.

    Also a value of another kind (SealedKind) that it cannot open; ``scope_id``
    is then the id of that value's owner. Its message names the owner and the
    key id, never what the value holds.
    """

    def __init__(
        self,
        scope_id: str,
        key_id: str | None,
        reason: str,
        *,
        kind: SealedKind = SCOPE_RECORD,
    ) -> None:
        super().__init__(f"The stored {kind.value} of {kind.owner} {scope_id!r} {reason}")
        self.scope_id = scope_id
        self.key_id = key_id


class UnknownRecordKeyError(ScopeRecordError):
    """A stored scope record sealed with a key id no setting gives.

    Neither OPAL_SCOPES_SECRETS_KEY nor OPAL_SCOPES_SECRETS_OLD_KEYS gives it.
    """


def _parse_key(spec: str, setting: str, where: str) -> tuple[str, bytes]:
    """The key id and the key ``spec`` writes.

    Raises:
        ValueError: ``spec`` is not ``<key id>:<base64 of 32 bytes>``. The
            message names ``setting`` and ``where``, and never the key, nor
            a key id that is not one.
    """
    form = f"<key id>:<base64 of {_KEY_BYTES} bytes>"
    key_id, colon, material = spec.strip().partition(":")
    if not colon:
        msg = f"{setting} ({where}) has no colon: write a key as {form}"
        raise ValueError(msg)
    if not _KEY_ID_RE.fullmatch(key_id):
        msg = f"{setting} ({where}): a key id is {_KEY_ID_RULE}; write a key as {form}"
        raise ValueError(msg)
    try:
        key = base64.b64decode(material.strip(), validate=True)
    except ValueError:
        msg = (
            f"{setting} (key {key_id!r}): what follows the key id is not base64: "
            f"write a key as {form}, the base64 made with `openssl rand -base64 32`"
        )
        raise ValueError(msg) from None
    if len(key) != _KEY_BYTES:
        msg = (
            f"{setting} (key {key_id!r}) is {len(key)} bytes, not {_KEY_BYTES}: "
            "make one with `openssl rand -base64 32`"
        )
        raise ValueError(msg)
    return key_id, key


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _envelope_bytes(owner_id: str, envelope: dict[str, Any], field: str, kind: SealedKind) -> bytes:
    value = envelope[field]
    if isinstance(value, str):
        try:
            return base64.b64decode(value, validate=True)
        except ValueError:
            pass
    raise ScopeRecordError(
        owner_id, envelope["kid"], f"has a {field} that is not base64", kind=kind
    )


def _envelope(
    owner_id: str, stored: StoredValue, kind: SealedKind = SCOPE_RECORD
) -> dict[str, Any] | None:
    """The envelope ``stored`` is, None when it is a plain value.

    Raises:
        ScopeRecordError: ``stored`` starts as an envelope does but is not
            one this release reads.
    """
    raw = stored.encode("utf-8") if isinstance(stored, str) else stored
    if not _ENVELOPE_START.match(raw):
        return None
    try:
        envelope = json.loads(raw)
    except ValueError:
        envelope = None
    if not isinstance(envelope, dict) or set(envelope) != _ENVELOPE_FIELDS:
        raise ScopeRecordError(
            owner_id,
            None,
            f"is not a sealed {kind.value}: it is not a JSON object of exactly "
            f"{', '.join(sorted(_ENVELOPE_FIELDS))}",
            kind=kind,
        )
    key_id = envelope["kid"]
    if not isinstance(key_id, str) or not _KEY_ID_RE.fullmatch(key_id):
        raise ScopeRecordError(
            owner_id, None, f"has a key id that is not {_KEY_ID_RULE}", kind=kind
        )
    version = envelope["v"]
    if type(version) is not int or version != ENVELOPE_VERSION:
        raise ScopeRecordError(
            owner_id,
            key_id,
            f"is sealed in envelope version {version!r}, which this release does "
            f"not read (it reads {ENVELOPE_VERSION})",
            kind=kind,
        )
    return envelope


class RecordKeys:
    """The keys scope records are sealed and opened with.

    Holds the key records are sealed with, if any, and every key they are
    opened with.
    """

    def __init__(self, key: str | None, old_keys: Sequence[str]) -> None:
        """Read the keys as the two settings write them.

        Args:
            key: OPAL_SCOPES_SECRETS_KEY's value; None or blank for none.
            old_keys: OPAL_SCOPES_SECRETS_OLD_KEYS's entries; blank ones are
                skipped.

        Raises:
            ValueError: a key is not ``<key id>:<base64 of 32 bytes>``, or
                a key id is given twice. The message names the setting, and
                never a key.
        """
        self._ciphers: dict[str, AESGCM] = {}
        self._sealing_key_id: str | None = None
        if key is not None and key.strip():
            self._sealing_key_id = self._add(key, KEY_SETTING, "the key")
        for index, spec in enumerate(old_keys):
            if spec.strip():
                self._add(spec, OLD_KEYS_SETTING, f"entry {index + 1}")

    @classmethod
    def from_settings(cls) -> RecordKeys:
        """The keys OPAL_SCOPES_SECRETS_KEY and OPAL_SCOPES_SECRETS_OLD_KEYS give.

        Raises:
            ValueError: as RecordKeys does.
        """
        return cls(
            opal_server_config.SCOPES_SECRETS_KEY,
            opal_server_config.SCOPES_SECRETS_OLD_KEYS or [],
        )

    def _add(self, spec: str, setting: str, where: str) -> str:
        key_id, key = _parse_key(spec, setting, where)
        if key_id in self._ciphers:
            msg = (
                f"{setting} ({where}) gives key id {key_id!r}, which "
                f"{KEY_SETTING} or {OLD_KEYS_SETTING} gives already: a key id "
                "names one key"
            )
            raise ValueError(msg)
        self._ciphers[key_id] = AESGCM(key)
        return key_id

    @property
    def sealing_key_id(self) -> str | None:
        """The id of the key records are sealed with; None when they are stored plain."""
        return self._sealing_key_id

    def seal(self, scope_id: str, record: bytes, *, kind: SealedKind = SCOPE_RECORD) -> str:
        """The envelope that stores ``record`` sealed with the key of ``sealing_key_id``.

        ``record`` is the JSON of scope ``scope_id``, or a value of another
        ``kind`` and ``scope_id`` the id of its owner.

        Raises:
            RuntimeError: there is no key to seal with.
        """
        key_id = self._sealing_key_id
        if key_id is None:
            msg = (
                f"a {kind.value} of a {kind.owner} is sealed only with {KEY_SETTING} set; "
                "check sealing_key_id first"
            )
            raise RuntimeError(msg)
        nonce = os.urandom(_NONCE_BYTES)
        sealed = self._ciphers[key_id].encrypt(nonce, record, kind.bound_data(scope_id))
        envelope = {
            "v": ENVELOPE_VERSION,
            "kid": key_id,
            "nonce": _b64(nonce),
            "ct": _b64(sealed),
        }
        return json.dumps(envelope, separators=(",", ":"))

    def open(self, scope_id: str, stored: StoredValue) -> StoredValue:
        """The JSON of scope ``scope_id`` that ``stored``, its stored value, holds.

        A plain record is returned as it is, an envelope opened.

        Raises:
            UnknownRecordKeyError: an envelope that names a key these keys
                do not hold.
            ScopeRecordError: an envelope that does not open with its key
                (it is not this scope's, it was altered, or other key bytes
                were given that key id), or that is not one this release
                reads.
        """
        envelope = _envelope(scope_id, stored)
        if envelope is None:
            return stored
        return self._decrypt(scope_id, envelope, SCOPE_RECORD)

    def open_sealed(self, owner_id: str, stored: StoredValue, *, kind: SealedKind) -> bytes:
        """What ``stored``, a value of ``kind`` that belongs to ``owner_id``, holds.

        For a kind that is never stored plain: anybody who can write to Redis
        can write a plain value, and only a server with the key a sealed one.

        Raises:
            UnknownRecordKeyError: as ``open`` does.
            ScopeRecordError: as ``open`` does, and for a plain value.
        """
        envelope = _envelope(owner_id, stored, kind)
        if envelope is None:
            raise ScopeRecordError(owner_id, None, "is not sealed", kind=kind)
        return self._decrypt(owner_id, envelope, kind)

    def _decrypt(self, owner_id: str, envelope: dict[str, Any], kind: SealedKind) -> bytes:
        """What an envelope that belongs to ``owner_id`` holds; raises as ``open`` does."""
        key_id = envelope["kid"]
        cipher = self._ciphers.get(key_id)
        if cipher is None:
            raise UnknownRecordKeyError(
                owner_id,
                key_id,
                f"is sealed with key {key_id!r}, which neither {KEY_SETTING} nor "
                f"{OLD_KEYS_SETTING} gives: give that key in one of them",
                kind=kind,
            )
        nonce = _envelope_bytes(owner_id, envelope, "nonce", kind)
        sealed = _envelope_bytes(owner_id, envelope, "ct", kind)
        if len(nonce) != _NONCE_BYTES or len(sealed) < _TAG_BYTES:
            raise ScopeRecordError(
                owner_id,
                key_id,
                f"has a nonce that is not {_NONCE_BYTES} bytes, or a ct shorter than {_TAG_BYTES}",
                kind=kind,
            )
        try:
            return cipher.decrypt(nonce, sealed, kind.bound_data(owner_id))
        except InvalidTag:
            raise ScopeRecordError(
                owner_id,
                key_id,
                f"does not open with key {key_id!r}: it does not belong to {kind.owner} "
                f"{owner_id!r} (a {kind.value} copied from another {kind.owner}'s key), it was "
                "altered, or it was sealed with other key bytes under that key id",
                kind=kind,
            ) from None

    def rewrite(self, scope_id: str, stored: StoredValue) -> StoredValue | None:
        """What to store in place of ``stored`` for it to be in these keys' form.

        ``stored`` is the stored value of scope ``scope_id``; the form these
        keys store a record in is sealed with the key of ``sealing_key_id``,
        or, with none, the record's JSON (the way back). None when it is in
        that form already; a record sealed with that key is opened all the
        same, so that one sealed with other key bytes under its key id fails
        here.

        Raises:
            ScopeRecordError: as ``open`` does.
        """
        envelope = _envelope(scope_id, stored)
        stored_key_id = None if envelope is None else envelope["kid"]
        record = self.open(scope_id, stored)
        if stored_key_id == self._sealing_key_id:
            return None
        if self._sealing_key_id is None:
            return record
        if isinstance(record, str):
            record = record.encode("utf-8")
        return self.seal(scope_id, record)


def validate_record_key_settings() -> None:
    """Stop a scopes server whose record key settings cannot work.

    Checks OPAL_SCOPES_SECRETS_KEY and OPAL_SCOPES_SECRETS_OLD_KEYS before the
    server starts, as its other scope settings are checked; without
    OPAL_SCOPES nothing is checked.

    Raises:
        ValueError: as RecordKeys does; the message names the setting.
    """
    if opal_server_config.SCOPES:
        RecordKeys.from_settings()
