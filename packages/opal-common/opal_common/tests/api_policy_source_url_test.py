"""Where an API policy source requests its bundle from, and what the logs show of that URL.

The bundle is requested from ``OPAL_POLICY_BUNDLE_URL`` followed by ``/bundle.tar.gz``. A URL with
a query string whose path names the bundle already, as a signed URL of a storage service does
(Azure Blob Storage SAS, Amazon S3 or Google Cloud Storage pre-signed), is requested as written,
its query string at its end and its percent-encoding unchanged. Every other URL is requested as
before, a query string included. No request has a Content-Type header, which a signature may cover.
The signature in such a query never reaches the logs, and an AWS S3 server's signature covers the
path, in the form it is requested in, and the query string. A request with a token carries its own
Authorization header whatever ``~/.netrc`` holds for the server's host; one without carries the
netrc file's credentials, as before. Each URL requested, a redirect's too, goes through the proxy
that the environment gives it, with that proxy's credentials, as before.
"""

import io
import tarfile
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from pathlib import Path

import aiohttp
import pytest
from aiohttp import encode_basic_auth, web
from aiohttp.test_utils import TestServer
from fastapi.exceptions import HTTPException
from opal_common import utils
from opal_common.http_utils import UnexpectedStatusError
from opal_common.sources.api_policy_source import ApiPolicySource
from opal_common.tests.http_env_fixtures import (
    NETRC_ENTRIES,
    NETRC_PASSWORD,
    NETRC_USER,
    PROXY_AUTHORIZATION,
    ProxiedRequest,
    clear_proxy_env,
    redirecting_proxy,
    write_netrc,
)
from opal_common.tests.redaction_fixtures import capture_logs
from opal_common.utils import build_aws_rest_auth_headers
from opal_server.config import PolicyBundleServerType

#: An Azure Blob Storage SAS, and the parameters the service reads from it.
AZURE_SAS = "sv=2024-11-04&sr=b&sp=r&se=2027-01-01T00%3A00%3A00Z&spr=https&sig=FAKE%2BSAS%2Fsig%3D"
AZURE_SAS_PARAMS = {
    "sv": "2024-11-04",
    "sr": "b",
    "sp": "r",
    "se": "2027-01-01T00:00:00Z",
    "spr": "https",
    "sig": "FAKE+SAS/sig=",
}
#: An Amazon S3 pre-signed URL's query string, and the parameters S3 reads from it.
S3_PRESIGNED = (
    "X-Amz-Algorithm=AWS4-HMAC-SHA256"
    "&X-Amz-Credential=FAKEKEYID%2F20270101%2Fus-east-1%2Fs3%2Faws4_request"
    "&X-Amz-Date=20270101T000000Z&X-Amz-Expires=900&X-Amz-SignedHeaders=host"
    "&X-Amz-Security-Token=FAKE-SESSION-TOKEN&X-Amz-Signature=FAKE-S3-SIGNATURE"
)
S3_PRESIGNED_PARAMS = {
    "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
    "X-Amz-Credential": "FAKEKEYID/20270101/us-east-1/s3/aws4_request",
    "X-Amz-Date": "20270101T000000Z",
    "X-Amz-Expires": "900",
    "X-Amz-SignedHeaders": "host",
    "X-Amz-Security-Token": "FAKE-SESSION-TOKEN",
    "X-Amz-Signature": "FAKE-S3-SIGNATURE",
}
#: What of those query strings is a credential, which no log may show.
SECRETS = ("FAKE+SAS", "FAKE%2BSAS", "FAKEKEYID", "FAKE-SESSION-TOKEN", "FAKE-S3-SIGNATURE")


@pytest.fixture(autouse=True)
def _own_http_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No proxy and an empty netrc file, whatever the machine running the tests has."""
    clear_proxy_env(monkeypatch)
    write_netrc(monkeypatch, tmp_path, "")


def _bundle() -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        data = b"package policy\n"
        info = tarfile.TarInfo("policy.rego")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


@dataclass
class _Request:
    #: The path, percent-decoded.
    path: str
    #: The query string's parameters, percent-decoded.
    query: dict[str, str]
    #: The path and the query string as the request carried them.
    raw: str
    #: The Authorization header, None when absent.
    authorization: str | None = None
    #: The Content-Type header, None when absent.
    content_type: str | None = None


@dataclass
class _BundleServer:
    """Answers every path with ``status`` and ``body``, and records each request.

    With ``redirect_to``, it answers with a redirect to that URL instead.
    """

    status: int = 200
    body: bytes = field(default_factory=_bundle)
    requests: list[_Request] = field(default_factory=list)
    redirect_to: str | None = None

    async def handle(self, request: web.Request) -> web.Response:
        self.requests.append(
            _Request(
                request.path,
                dict(request.query),
                request.raw_path,
                request.headers.get("Authorization"),
                request.headers.get("Content-Type"),
            )
        )
        if self.redirect_to is not None:
            return web.Response(status=302, headers={"Location": self.redirect_to})
        return web.Response(status=self.status, body=self.body)

    @asynccontextmanager
    async def serving(self) -> AsyncGenerator[TestServer]:
        """Serves on a free port, without an access log.

        It stands for a storage service, whose log is not OPAL's. Its access log would name
        each URL requested, query included, and once a test has called ``configure_logs``,
        which sends the standard logging to loguru, ``capture_logs`` would capture it.
        """
        app = web.Application()
        app.router.add_get("/{tail:.*}", self.handle)
        server = TestServer(app)
        await server.start_server(access_log=None)
        try:
            yield server
        finally:
            await server.close()


def _source(
    url: str,
    tmp_path: Path,
    token: str | None = None,
    server_type: PolicyBundleServerType = PolicyBundleServerType.HTTP,
) -> ApiPolicySource:
    return ApiPolicySource(
        url,
        str(tmp_path / "clone"),
        token=token,
        token_id=KEY_ID,
        region=REGION,
        bundle_server_type=server_type,
        policy_bundle_path=str(tmp_path / "bundle.tar.gz"),
    )


async def _requested(
    suffix: str,
    tmp_path: Path,
    token: str | None = None,
    server_type: PolicyBundleServerType = PolicyBundleServerType.HTTP,
) -> _Request:
    """The request a fetch sends for the bundle URL that is the server's address and ``suffix``."""
    server = _BundleServer()
    async with server.serving() as test_server:
        base = str(test_server.make_url("")).rstrip("/")
        source = _source(base + suffix, tmp_path, token, server_type)
        downloaded, _previous, _current = await source.fetch_policy_bundle_from_api_source(
            source.remote_source_url, token
        )
    assert downloaded, "the bundle was not downloaded"
    [request] = server.requests
    return request


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "params"),
    [(AZURE_SAS, AZURE_SAS_PARAMS), (S3_PRESIGNED, S3_PRESIGNED_PARAMS)],
    ids=["azure-sas", "s3-presigned"],
)
async def test_a_url_with_a_query_that_names_the_bundle_is_requested_as_written(
    tmp_path: Path, query: str, params: dict[str, str]
) -> None:
    request = await _requested(f"/container/policies/bundle.tar.gz?{query}", tmp_path)

    assert request.raw == f"/container/policies/bundle.tar.gz?{query}"
    assert request.path == "/container/policies/bundle.tar.gz"
    assert request.query == params


@pytest.mark.asyncio
async def test_a_signed_url_with_a_character_to_encode_is_encoded_by_the_http_client(
    tmp_path: Path,
) -> None:
    """Mutation: sent as written, the space ended the URL in the request line."""
    request = await _requested("/my policies/bundle.tar.gz?sig=FAKE SIG", tmp_path)

    assert request.raw == "/my%20policies/bundle.tar.gz?sig=FAKE+SIG"


@pytest.mark.asyncio
async def test_a_signed_url_with_a_port_out_of_range_is_refused_by_the_http_client(
    tmp_path: Path,
) -> None:
    """Mutation: marked as encoded without a check, the URL raised a bare ValueError."""
    source = _source("http://127.0.0.1:99999/bundle.tar.gz?sig=FAKE", tmp_path)

    with pytest.raises(aiohttp.InvalidURL):
        await source.fetch_policy_bundle_from_api_source(source.remote_source_url, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "suffix", ["/policies", "/policies/bundle.tar.gz?sig=FAKE"], ids=["folder", "signed-url"]
)
async def test_the_bundle_request_has_no_content_type(tmp_path: Path, suffix: str) -> None:
    """A Version 2 signature of S3 or Google Cloud Storage covers it, as empty for a plain GET.

    Mutation: with the header, the service refused the signed URL.
    """
    request = await _requested(suffix, tmp_path)

    assert request.content_type is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("suffix", "path", "params"),
    [
        ("/download?path=policies", "/download", {"path": "policies/bundle.tar.gz"}),
        ("/container?sig=FAKE", "/container", {"sig": "FAKE/bundle.tar.gz"}),
        (
            "/policies/mybundle.tar.gz?sig=FAKE",
            "/policies/mybundle.tar.gz",
            {"sig": "FAKE/bundle.tar.gz"},
        ),
        (
            "/policies/BUNDLE.TAR.GZ?sig=FAKE",
            "/policies/BUNDLE.TAR.GZ",
            {"sig": "FAKE/bundle.tar.gz"},
        ),
    ],
    ids=["query-only", "query-on-folder", "other-file-name", "other-case"],
)
async def test_a_url_with_a_query_that_does_not_name_the_bundle_is_requested_as_before(
    tmp_path: Path, suffix: str, path: str, params: dict[str, str]
) -> None:
    request = await _requested(suffix, tmp_path)

    assert request.path == path
    assert request.query == params


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("suffix", "raw"),
    [
        ("", "/bundle.tar.gz"),
        ("/policies", "/policies/bundle.tar.gz"),
        ("/policies/bundle.tar.gz", "/policies/bundle.tar.gz/bundle.tar.gz"),
        ("/policies/bundle.tar.gz?", "/policies/bundle.tar.gz?/bundle.tar.gz"),
    ],
    ids=["address-only", "folder", "names-the-bundle", "empty-query"],
)
async def test_a_url_without_a_query_is_requested_as_before(
    tmp_path: Path, suffix: str, raw: str
) -> None:
    request = await _requested(suffix, tmp_path)

    assert request.raw == raw


@pytest.mark.asyncio
async def test_a_url_that_cannot_be_read_is_refused_by_the_http_client_as_before(
    tmp_path: Path,
) -> None:
    source = _source("http://[::1/policies/bundle.tar.gz?sig=FAKE-SAS-SIGNATURE", tmp_path)

    with capture_logs() as logs, pytest.raises(aiohttp.InvalidURL) as error:
        await source.check_for_changes()

    assert str(error.value).endswith("?sig=FAKE-SAS-SIGNATURE/bundle.tar.gz")
    assert "is made again until it works: Invalid" in logs.combined
    assert "FAKE-SAS-SIGNATURE" not in logs.combined


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "error_type"),
    [(404, HTTPException), (403, UnexpectedStatusError)],
    ids=["not-found", "forbidden"],
)
async def test_the_credentials_in_a_signed_url_are_not_logged(
    tmp_path: Path, status: int, error_type: type[Exception]
) -> None:
    server = _BundleServer(status=status, body=b"<Error><Code>AuthenticationFailed</Code></Error>")
    async with server.serving() as test_server:
        base = str(test_server.make_url("")).rstrip("/")
        url = f"{base}/container/bundle.tar.gz?{AZURE_SAS}&{S3_PRESIGNED}"
        source = _source(url, tmp_path)
        with capture_logs() as logs, pytest.raises(error_type) as error:
            await source.check_for_changes()

    [request] = server.requests
    assert request.query["sig"] == "FAKE+SAS/sig="
    assert "/container/bundle.tar.gz?sv=2024-11-04" in logs.combined
    assert "sig=***" in logs.combined
    for secret in SECRETS:
        assert secret not in logs.combined
        assert secret not in str(error.value)
        assert secret not in repr(error.value)


KEY_ID = "AKIDEXAMPLE"
SECRET_KEY = "SECRETEXAMPLE"
HOST = "bucket.s3.example"
REGION = "us-east-1"
#: The signature of a GET of /policies/bundle.tar.gz from HOST, with no query, at 2026-01-02
#: 03:04:05 UTC, as releases before the query was signed made it.
SIGNATURE_WITHOUT_QUERY = (
    "AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20260102/us-east-1/s3/aws4_request, "
    "SignedHeaders=host;x-amz-date, "
    "Signature=520c8918e746debdd46e938b669eb997973c5bc9e1edccc3096968f2c6e06065"
)


class _StillClock:
    """What the signature reads of ``datetime``: always 2026-01-02 03:04:05."""

    @classmethod
    def now(cls, tz: tzinfo | None = None) -> datetime:
        return datetime(2026, 1, 2, 3, 4, 5, tzinfo=tz)


@pytest.fixture
def still_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(utils, "datetime", _StillClock)


def _s3_source(url: str, tmp_path: Path) -> ApiPolicySource:
    return ApiPolicySource(
        url,
        str(tmp_path / "clone"),
        token_id=KEY_ID,
        region=REGION,
        bundle_server_type=PolicyBundleServerType.AWS_S3,
    )


def _signed(path: str, query: str = "") -> dict[str, str]:
    return build_aws_rest_auth_headers(KEY_ID, SECRET_KEY, HOST, path, REGION, query=query)


@pytest.mark.usefixtures("still_clock")
@pytest.mark.parametrize("folder", ["/policies", "/policies;v=1"], ids=["folder", "with-params"])
def test_an_s3_signature_of_a_url_without_a_query_signs_the_path_requested(
    tmp_path: Path, folder: str
) -> None:
    headers = _s3_source(f"https://{HOST}{folder}", tmp_path).build_auth_headers(
        SECRET_KEY, "bundle.tar.gz"
    )

    assert headers == _signed(f"{folder}/bundle.tar.gz")


@pytest.mark.usefixtures("still_clock")
def test_an_s3_signature_of_a_url_without_a_query_is_unchanged(tmp_path: Path) -> None:
    headers = _s3_source(f"https://{HOST}/policies", tmp_path).build_auth_headers(
        SECRET_KEY, "bundle.tar.gz"
    )

    assert headers["Authorization"] == SIGNATURE_WITHOUT_QUERY
    assert headers["x-amz-date"] == "20260102T030405Z"


@pytest.mark.usefixtures("still_clock")
def test_an_s3_signature_covers_the_query_of_a_url_that_names_the_bundle(tmp_path: Path) -> None:
    url = f"https://{HOST}/policies/bundle.tar.gz?versionId=7"

    headers = _s3_source(url, tmp_path).build_auth_headers(SECRET_KEY, "bundle.tar.gz")

    assert headers == _signed("/policies/bundle.tar.gz", "versionId=7")
    assert headers["Authorization"] != SIGNATURE_WITHOUT_QUERY


@pytest.mark.usefixtures("still_clock")
def test_an_s3_signature_covers_the_query_of_a_url_requested_as_before(tmp_path: Path) -> None:
    url = f"https://{HOST}/policies?versionId=7"

    headers = _s3_source(url, tmp_path).build_auth_headers(SECRET_KEY, "bundle.tar.gz")

    assert headers == _signed("/policies", "versionId=7/bundle.tar.gz")


@pytest.mark.usefixtures("still_clock")
@pytest.mark.parametrize(
    ("query", "same_as"),
    [
        ("b=2&a=1", "a=1&b=2"),
        ("key=a%2Fb", "key=a/b"),
        ("key=a%20b", "key=a b"),
        ("key=a+b", "key=a%20b"),
        ("key=%7e", "key=~"),
        ("acl", "acl="),
        ("a=1&&b=2", "a=1&b=2"),
    ],
    ids=[
        "order",
        "encoded-slash",
        "encoded-space",
        "plus",
        "encoded-tilde",
        "no-value",
        "empty-pair",
    ],
)
def test_an_s3_signature_reads_the_query_as_s3_does(query: str, same_as: str) -> None:
    assert _signed("/b/bundle.tar.gz", query) == _signed("/b/bundle.tar.gz", same_as)
    assert _signed("/b/bundle.tar.gz", query) != _signed("/b/bundle.tar.gz")


@pytest.mark.parametrize(
    ("query", "canonical"),
    [
        ("", ""),
        ("Param2=value2&Param1=value1", "Param1=value1&Param2=value2"),
        ("b=1&B=2", "B=2&b=1"),
        ("k=b&k=a", "k=a&k=b"),
        ("versionId=1%2f2&acl", "acl=&versionId=1%2F2"),
        ("a=x y~z-_.", "a=x%20y~z-_."),
        ("x=€", "x=%E2%82%AC"),
        ("x=%e2%82%ac", "x=%E2%82%AC"),
        ("a+b=x+y&c=x%2By", "a%20b=x%20y&c=x%2By"),
    ],
    ids=[
        "none",
        "sorted",
        "case",
        "same-name",
        "encoding",
        "unreserved",
        "utf-8",
        "upper-hex",
        "plus",
    ],
)
def test_the_query_an_s3_signature_covers_is_in_aws_canonical_form(
    query: str, canonical: str
) -> None:
    assert utils._aws_canonical_query(query) == canonical


@pytest.mark.usefixtures("still_clock")
@pytest.mark.parametrize(
    ("path", "canonical"),
    [
        ("/env=prod/bundle.tar.gz", "/env%3Dprod/bundle.tar.gz"),
        ("/my policies/bundle.tar.gz", "/my%20policies/bundle.tar.gz"),
        ("/a+b/bundle.tar.gz", "/a%2Bb/bundle.tar.gz"),
        ("/team@x/v(1)/bundle.tar.gz", "/team%40x/v%281%29/bundle.tar.gz"),
        ("/%c3%a9/bundle.tar.gz", "/%C3%A9/bundle.tar.gz"),
        ("/a%E9/bundle.tar.gz", "/a%E9/bundle.tar.gz"),
        ("/a-b_c.d~e/bundle.tar.gz", "/a-b_c.d~e/bundle.tar.gz"),
    ],
    ids=["equals", "space", "plus", "at-and-parentheses", "upper-hex", "not-utf-8", "unreserved"],
)
def test_the_path_an_s3_signature_covers_is_in_aws_canonical_form(
    path: str, canonical: str
) -> None:
    """S3 encodes the path that way before it checks the signature.

    Mutation: with the path signed as the URL has it, S3 refused a folder such as ``/env=prod``.
    """
    assert utils.aws_canonical_path(path) == canonical
    assert _signed(path) == _signed(canonical)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("suffix", "target"),
    [
        ("/policies", "/policies/bundle.tar.gz"),
        ("/env=prod", "/env%3Dprod/bundle.tar.gz"),
        ("/env%3Dprod", "/env%3Dprod/bundle.tar.gz"),
        ("/a+b", "/a%2Bb/bundle.tar.gz"),
        ("/env=prod/bundle.tar.gz?versionId=a%2fb", "/env%3Dprod/bundle.tar.gz?versionId=a%2fb"),
    ],
    ids=["unreserved", "equals", "encoded-equals", "plus", "names-the-bundle"],
)
async def test_an_s3_request_has_the_path_that_its_signature_covers(
    tmp_path: Path, suffix: str, target: str
) -> None:
    """A server with S3's API may check the signature against the path as it came.

    Mutation: with the path requested as the URL has it, such a server refused ``/env=prod``.
    """
    request = await _requested(suffix, tmp_path, SECRET_KEY, PolicyBundleServerType.AWS_S3)

    assert request.raw == target


@pytest.mark.asyncio
async def test_an_s3_request_to_a_port_out_of_range_is_refused_by_the_http_client(
    tmp_path: Path,
) -> None:
    """Mutation: with the path put into the URL without a check, it raised a bare ValueError."""
    source = _source(
        "http://127.0.0.1:99999/env=prod", tmp_path, SECRET_KEY, PolicyBundleServerType.AWS_S3
    )

    with pytest.raises(aiohttp.InvalidURL):
        await source.fetch_policy_bundle_from_api_source(source.remote_source_url, source.token)


async def _fetched_by(make_source: Callable[[str], ApiPolicySource]) -> _Request:
    """The request a source ``make_source`` makes for a local bundle server's URL sends."""
    server = _BundleServer()
    async with server.serving() as test_server:
        source = make_source(str(test_server.make_url("/policies")))
        downloaded, _previous, _current = await source.fetch_policy_bundle_from_api_source(
            source.remote_source_url, source.token
        )
    assert downloaded, "the bundle was not downloaded"
    [request] = server.requests
    return request


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", NETRC_ENTRIES.values(), ids=NETRC_ENTRIES.keys())
@pytest.mark.parametrize(
    ("server_type", "scheme"),
    [
        (PolicyBundleServerType.HTTP, "Bearer "),
        (PolicyBundleServerType.AWS_S3, "AWS4-HMAC-SHA256 "),
    ],
    ids=["http", "aws-s3"],
)
async def test_a_request_with_a_token_carries_it_whatever_the_netrc_file_holds(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    entry: str,
    server_type: PolicyBundleServerType,
    scheme: str,
) -> None:
    write_netrc(monkeypatch, tmp_path, entry)

    request = await _fetched_by(
        lambda url: ApiPolicySource(
            url,
            str(tmp_path / "clone"),
            token=SECRET_KEY,
            token_id=KEY_ID,
            region=REGION,
            bundle_server_type=server_type,
            policy_bundle_path=str(tmp_path / "bundle.tar.gz"),
        )
    )

    assert request.authorization is not None
    assert request.authorization.startswith(scheme)


@pytest.mark.asyncio
async def test_a_request_without_a_token_carries_the_netrc_file_s_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    write_netrc(monkeypatch, tmp_path, NETRC_ENTRIES["host"])

    request = await _fetched_by(lambda url: _source(url, tmp_path))

    assert request.authorization == encode_basic_auth(NETRC_USER, NETRC_PASSWORD)


FIRST_HOST = "first.example.invalid"
SECOND_HOST = "second.example.invalid"
BUNDLE_TOKEN = "FAKE-BUNDLE-TOKEN-000"
#: A fetch with a token, whose session has no trust_env, and one without.
WITH_AND_WITHOUT_A_TOKEN = pytest.mark.parametrize(
    "token", [None, BUNDLE_TOKEN], ids=["without-a-token", "with-a-token"]
)


@pytest.mark.asyncio
@WITH_AND_WITHOUT_A_TOKEN
@pytest.mark.parametrize(
    "target",
    [
        "/bucket/env%3Dprod/bundle.tar.gz?Expires=1&Signature=a%2Fb%2Bc%3D",
        "/cdn/%7Ebob/bundle.tar.gz?acl=%2f*~x%7Ey&sig=1",
    ],
    ids=["path-and-slash", "tilde-and-lower-hex"],
)
async def test_the_percent_encoding_of_a_signed_url_is_requested_unchanged(
    tmp_path: Path, target: str, token: str | None
) -> None:
    """A service that signs the text of a URL checks the text of the request.

    Mutation: given to aiohttp as a string, ``%3D`` in the path was sent as ``=``, and ``%2F`` in
    the query as ``/``.
    """
    request = await _requested(target, tmp_path, token)

    assert request.raw == target


@pytest.mark.asyncio
@WITH_AND_WITHOUT_A_TOKEN
async def test_a_redirect_to_another_origin_goes_through_the_proxy_with_its_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, token: str | None
) -> None:
    """As before: each URL takes the proxy, and its credentials, that the environment gives it.

    The token goes to the bundle server's origin only, as aiohttp sends an Authorization header.

    Mutation: with the proxy options of the first URL kept for the redirect, aiohttp dropped the
    proxy's credentials of an http request at the other origin, and the proxy answered 407.
    """
    with redirecting_proxy({FIRST_HOST: f"http://{SECOND_HOST}/bundle.tar.gz"}, _bundle()) as proxy:
        monkeypatch.setenv("HTTP_PROXY", str(proxy.url))
        source = _source(f"http://{FIRST_HOST}/policies", tmp_path, token)
        downloaded, _previous, _current = await source.fetch_policy_bundle_from_api_source(
            source.remote_source_url, source.token
        )

    assert downloaded, "the bundle was not downloaded"
    authorization = None if token is None else f"Bearer {token}"
    assert proxy.requests == [
        ProxiedRequest("GET", FIRST_HOST, authorization, PROXY_AUTHORIZATION),
        ProxiedRequest("GET", SECOND_HOST, None, PROXY_AUTHORIZATION),
    ]


@pytest.mark.asyncio
@WITH_AND_WITHOUT_A_TOKEN
async def test_a_redirect_to_a_host_no_proxy_names_goes_to_it_directly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, token: str | None
) -> None:
    """As before: NO_PROXY is read for each URL requested.

    Mutation: with the proxy of the first URL kept for the redirect, the proxy got the second
    request too.
    """
    server = _BundleServer()
    async with server.serving() as test_server:
        direct = str(test_server.make_url("/policies/bundle.tar.gz"))
        with redirecting_proxy({FIRST_HOST: direct}, b"not the bundle") as proxy:
            monkeypatch.setenv("HTTP_PROXY", str(proxy.url))
            monkeypatch.setenv("NO_PROXY", "127.0.0.1")
            source = _source(f"http://{FIRST_HOST}/policies", tmp_path, token)
            downloaded, _previous, _current = await source.fetch_policy_bundle_from_api_source(
                source.remote_source_url, source.token
            )

    assert downloaded, "the bundle was not downloaded"
    assert [request.host for request in proxy.requests] == [FIRST_HOST]
    assert [(request.path, request.authorization) for request in server.requests] == [
        ("/policies/bundle.tar.gz", None)
    ]


@pytest.mark.asyncio
@WITH_AND_WITHOUT_A_TOKEN
async def test_a_redirect_from_a_host_no_proxy_names_goes_through_the_proxy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, token: str | None
) -> None:
    """As before: the redirect from a bundle server reached directly takes the proxy it needs.

    Mutation: with the proxy options of the first URL, none, kept for the redirect, the second
    request went directly to a host that does not resolve.
    """
    server = _BundleServer(redirect_to=f"http://{SECOND_HOST}/bundle.tar.gz")
    async with server.serving() as test_server:
        with redirecting_proxy({}, _bundle()) as proxy:
            monkeypatch.setenv("HTTP_PROXY", str(proxy.url))
            monkeypatch.setenv("NO_PROXY", "127.0.0.1")
            source = _source(str(test_server.make_url("/policies")), tmp_path, token)
            downloaded, _previous, _current = await source.fetch_policy_bundle_from_api_source(
                source.remote_source_url, source.token
            )

    assert downloaded, "the bundle was not downloaded"
    authorization = None if token is None else f"Bearer {token}"
    assert [(request.path, request.authorization) for request in server.requests] == [
        ("/policies/bundle.tar.gz", authorization)
    ]
    assert proxy.requests == [ProxiedRequest("GET", SECOND_HOST, None, PROXY_AUTHORIZATION)]


@pytest.mark.asyncio
@WITH_AND_WITHOUT_A_TOKEN
async def test_a_bundle_server_that_keeps_redirecting_is_given_up_on(
    tmp_path: Path, token: str | None
) -> None:
    """As aiohttp gives up on it: the fetch fails, and the next check asks again."""
    server = _BundleServer()
    async with server.serving() as test_server:
        server.redirect_to = str(test_server.make_url("/policies/bundle.tar.gz"))
        source = _source(str(test_server.make_url("/policies")), tmp_path, token)
        with pytest.raises(aiohttp.TooManyRedirects):
            await source.fetch_policy_bundle_from_api_source(source.remote_source_url, source.token)

    authorization = None if token is None else f"Bearer {token}"
    assert {request.authorization for request in server.requests} == {authorization}
