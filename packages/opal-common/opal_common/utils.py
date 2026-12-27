# loguru's Logger exists only in its type stubs: the annotations stay strings.
from __future__ import annotations

import glob
import hashlib
import hmac
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote, unquote_plus, unquote_to_bytes

from opal_common.config import opal_common_config
from opal_common.http_utils import (
    FetchedResponseTooLargeError,
    UnexpectedStatusError,
    aiohttp_body_encoding,
    read_limited_body,
)

if TYPE_CHECKING:
    import aiohttp
    from _typeshed import SupportsRichComparison
    from loguru import Logger

#: The most of an error reply's body read and logged, in bytes.
ERROR_BODY_MAX_BYTES = 64 * 1024


def get_filepaths_with_glob(root_path: str, file_regex: str) -> list[str]:
    """The paths that the glob pattern ``file_regex`` matches under ``root_path``."""
    # glob.glob, unlike Path.glob, skips hidden names and takes an absolute pattern.
    return glob.glob(os.path.join(root_path, file_regex))  # noqa: PTH207, PTH118  # see above


def hash_file(tmp_file_path: str | os.PathLike[str]) -> str:
    """The SHA-256 hex digest of the file at ``tmp_file_path``."""
    buf_size = 65536  # lets read stuff in 64kb chunks!
    sha256_hash = hashlib.sha256()
    with Path(tmp_file_path).open("rb") as file:
        while True:
            data = file.read(buf_size)
            if not data:
                break
            sha256_hash.update(data)
    return sha256_hash.hexdigest()


def _error_body_cap() -> int:
    limit = opal_common_config.HTTP_FETCHER_MAX_RESPONSE_BYTES
    if limit > 0:
        return min(ERROR_BODY_MAX_BYTES, limit)
    return ERROR_BODY_MAX_BYTES


async def throw_if_bad_status_code(
    response: aiohttp.ClientResponse,
    expected: list[int],
    logger: Logger | None = None,
    log_level: str = "WARNING",
) -> aiohttp.ClientResponse:
    """Returns the response if its status is expected, else logs it and raises.

    The body of an unexpected reply is read up to 64 KiB, or up to
    OPAL_HTTP_FETCHER_MAX_RESPONSE_BYTES when that is smaller, counted after
    decompression, and logged at ``log_level``: parsed when it is JSON, else as
    text. A longer body is logged as over the cap, without its contents. The
    response is released either way.

    Raises:
        UnexpectedStatusError: if the status is not in ``expected``.
    """
    if response.status in expected:
        return response

    cap = _error_body_cap()
    try:
        body = await read_limited_body(response, str(response.url), cap)
    except FetchedResponseTooLargeError:
        if logger:
            logger.log(
                log_level,
                "Unexpected response code {status}: its body is over {cap} bytes and is not shown",
                status=response.status,
                cap=cap,
            )
    else:
        # Not necessarily JSON, e.g. an HTML 502 page from a proxy
        text = body.decode(aiohttp_body_encoding(response), errors="replace")
        try:
            details = json.loads(text)
        except json.JSONDecodeError:
            details = text
        if logger:
            logger.log(
                log_level,
                "Unexpected response code {status}: {details}",
                status=response.status,
                details=details,
            )
    msg = f"unexpected response code while fetching bundle: {response.status}"
    raise UnexpectedStatusError(msg, response.status)


def tuple_to_dict(tup: tuple[str, str]) -> dict[str, str]:
    """A dict of the one ``(key, value)`` pair ``tup``."""
    return dict([tup])


def get_authorization_header(token: str) -> tuple[str, str]:
    """The ``(name, value)`` of the Authorization header that carries ``token`` as a bearer."""
    return "Authorization", f"Bearer {token}"


def aws_canonical_path(path: str) -> str:
    """``path`` as an AWS signature (version 4) of a request to S3 covers it.

    It is percent-decoded, then encoded again with only letters, digits, ``-_.~`` and ``/`` left
    as they are. See https://docs.aws.amazon.com/IAM/latest/UserGuide/create-signed-request.html.
    """
    return quote(unquote_to_bytes(path), safe="/")


def _aws_canonical_query(query: str) -> str:
    """``query`` as an AWS signature (version 4) covers it.

    Each name and value is decoded, a ``+`` to a space, then encoded again with only letters,
    digits and ``-_.~`` left as they are; the pairs are sorted by name, then by value, and a name
    without a value gets an empty one. See
    https://docs.aws.amazon.com/IAM/latest/UserGuide/create-signed-request.html.
    """
    pairs: list[tuple[str, str]] = []
    for pair in query.split("&"):
        if not pair:
            continue
        name, _, value = pair.partition("=")
        pairs.append((quote(unquote_plus(name), safe=""), quote(unquote_plus(value), safe="")))
    return "&".join(f"{name}={value}" for name, value in sorted(pairs))


def build_aws_rest_auth_headers(
    key_id: str, secret_key: str, host: str, path: str, region: str, *, query: str = ""
) -> dict[str, str]:
    """Use the AWS signature algorithm to generate the HTTP headers.

    See https://docs.aws.amazon.com/AmazonS3/latest/userguide/RESTAuthentication.html.

    Args:
        key_id (str): Access key (aka user ID) of an account in the S3 service.
        secret_key (str): Secret key (aka password) of an account in the S3 service.
        host (str): S3 storage host
        path (str): path to bundle file in s3 storage (including bucket). The signature
            covers its ``aws_canonical_path``, the path to request.
        region (str): region of the S3 storage
        query (str): the query string of the request's URL, without its ``?``, which the
            signature covers too. Defaults to none.

    Returns:
        http headers
    """

    def sign(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()

    def get_signature_key(key: str, date_stamp: str, region_name: str, service_name: str) -> bytes:
        k_date = sign(("AWS4" + key).encode("utf-8"), date_stamp)
        k_region = sign(k_date, region_name)
        k_service = sign(k_region, service_name)
        return sign(k_service, "aws4_request")

    # SHA256 of empty string.  This is needed when S3 request payload is empty.
    sha256_empty = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"

    t = datetime.now(UTC)
    amzdate = t.strftime("%Y%m%dT%H%M%SZ")
    datestamp = t.strftime("%Y%m%d")

    canonical_headers = "host:" + host + "\n" + "x-amz-date:" + amzdate + "\n"
    signed_headers = "host;x-amz-date"

    payload_hash = hashlib.sha256(b"").hexdigest()

    canonical_request = (
        "GET"
        "\n"
        + aws_canonical_path(path)
        + "\n"
        + _aws_canonical_query(query)
        + "\n"
        + canonical_headers
        + "\n"
        + signed_headers
        + "\n"
        + payload_hash
    )

    algorithm = "AWS4-HMAC-SHA256"
    credential_scope = datestamp + "/" + region + "/" + "s3" + "/" + "aws4_request"

    string_to_sign = (
        algorithm
        + "\n"
        + amzdate
        + "\n"
        + credential_scope
        + "\n"
        + hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()
    )
    signing_key = get_signature_key(secret_key, datestamp, region, "s3")
    signature = hmac.new(signing_key, (string_to_sign).encode("utf-8"), hashlib.sha256).hexdigest()

    authorization_header = (
        algorithm
        + " "
        + "Credential="
        + key_id
        + "/"
        + credential_scope
        + ", "
        + "SignedHeaders="
        + signed_headers
        + ", "
        + "Signature="
        + signature
    )

    return {
        "x-amz-date": amzdate,
        "x-amz-content-sha256": sha256_empty,
        "Authorization": authorization_header,
    }


def sorted_list_from_set[T: SupportsRichComparison](s: set[T]) -> list[T]:
    """The items of ``s``, sorted."""
    items = list(s)
    items.sort()
    return items
