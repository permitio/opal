"""Checks the policy store path a data update writes to."""

import re
from typing import Never
from urllib.parse import unquote

_PERCENT_ESCAPE = re.compile(r"%[0-9A-Fa-f]{2}")
_URL_DELIMITERS = ("?", "#", "\\")
_ENCODED_SEPARATORS = ("/", "\\")
# ASCII control characters: everything below the space character, and DEL
_FIRST_PRINTABLE_CODE = 0x20
_DELETE_CODE = 0x7F


def _has_control_character(text: str) -> bool:
    return any(ord(char) < _FIRST_PRINTABLE_CODE or ord(char) == _DELETE_CODE for char in text)


def _check_segment(path: str, segment: str) -> None:
    def refuse(reason: str) -> Never:
        msg = f"dst_path {path!r} {reason}"
        raise ValueError(msg)

    for delimiter in _URL_DELIMITERS:
        if delimiter in segment:
            refuse(f"contains {delimiter!r}")
    # the policy store decodes each segment once, as OPA does
    decoded = unquote(segment)
    if decoded in (".", ".."):
        refuse("has a '.' or '..' segment")
    if _has_control_character(decoded):
        refuse("contains a control character")
    for separator in _ENCODED_SEPARATORS:
        if separator in decoded:
            refuse("encodes a path separator")
    if _PERCENT_ESCAPE.search(decoded):
        refuse("is percent-encoded twice")


def normalize_data_path(path: str) -> str:
    r"""Returns the policy store data path a data entry's ``dst_path`` names.

    The path must stay under the store's data API: it is refused when a
    segment, as written or once percent-decoded, is ``.`` or ``..``, holds a
    ``/`` or ``\\``, a control character or another percent escape, or when it
    contains ``?``, ``#`` or ``\\``. Other characters, and percent escapes
    of other characters, are kept as given.

    Args:
        path: the ``dst_path`` of a data entry, or a key of the fetched
            document under the data root.

    Returns:
        The path with a leading ``/`` and no empty segments; ``""`` and ``"/"``
        (the data root) are returned as given.

    Raises:
        ValueError: if the path would reach outside the data API.
    """
    segments = [segment for segment in path.split("/") if segment]
    for segment in segments:
        _check_segment(path, segment)
    if not segments:
        return "/" if path.startswith("/") else ""
    return "/" + "/".join(segments)
