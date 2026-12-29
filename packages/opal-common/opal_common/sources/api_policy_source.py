import asyncio
import contextlib
import gzip
import re
import tarfile
import zlib
from collections.abc import Callable  # noqa: TC003  # module_annotations_test evaluates annotations
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import IO, Literal, override
from urllib.parse import urlsplit

import aiohttp
from fastapi import status
from fastapi.exceptions import HTTPException
from git.objects import Commit  # noqa: TC002  # inspect.signature evaluates annotations
from opal_common.async_utils import run_sync, run_to_its_end
from opal_common.git_utils.tar_file_to_local_git_extractor import (
    EmptyBundleError,
    TarFileToLocalGitExtractor,
)
from opal_common.http_utils import get_through_env_proxy, redact_url
from opal_common.logger import logger
from opal_common.logging_utils.errors import describe_error
from opal_common.security.bundle_limits import (
    DEFAULT_MAX_FILES,
    DEFAULT_MAX_UNPACKED_BYTES,
    BundleOverLimitError,
)
from opal_common.security.tarsafe import TarSafeError
from opal_common.sources.base_policy_source import BasePolicySource
from opal_common.utils import (
    aws_canonical_path,
    build_aws_rest_auth_headers,
    get_authorization_header,
    hash_file,
    throw_if_bad_status_code,
    tuple_to_dict,
)
from opal_server.config import PolicyBundleServerType
from yarl import URL

BundleHash = str
#: The bundle a fetch downloaded (False when there is no new one), the hash or
#: ETag of the bundle before it, and that of the bundle the server has.
FetchResult = tuple[Path | Literal[False], BundleHash | None, BundleHash | None]

#: The largest bundle the source downloads unless told otherwise: 1 GiB.
DEFAULT_MAX_BUNDLE_BYTES = 1024**3
#: The name of the bundle's file on the bundle server.
_BUNDLE_FILE_NAME = "bundle.tar.gz"
#: A URL with nothing left to percent-encode: only the characters RFC 3986 allows in one, and
#: two hexadecimal digits after each ``%``.
_ENCODED_URL = re.compile(r"(?:[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=]|%[0-9A-Fa-f]{2})+")
_DOWNLOAD_CHUNK_BYTES = 64 * 1024
#: Seconds the initial load waits after a failure, and after the first refusal
#: of a bundle over a limit.
_INITIAL_RETRY_SECONDS = 5
#: The longest the initial load waits after a bundle over a limit.
_TOO_LARGE_MAX_WAIT_SECONDS = 300

# What a bundle that is damaged, unsafe or empty fails with, whenever it is applied.
_UNUSABLE_BUNDLE = (
    TarSafeError,
    EmptyBundleError,
    tarfile.TarError,
    gzip.BadGzipFile,
    zlib.error,
    EOFError,
)


class PolicyBundleRefusedError(ValueError):
    """The bundle server sent a bundle that is refused for what it holds.

    It is damaged, unsafe, empty or over a limit. The last policy stays served.
    """


class PolicyBundleTooLargeError(PolicyBundleRefusedError):
    """The bundle server sent a bundle over a limit: on its size, unpacked size or files."""


class ApiPolicySource(BasePolicySource):
    """Watches an OPA-like bundle server for changes.

    It can trigger callbacks when detecting a new bundle.

    Checking for changes is done by sending an HTTP GET request to the remote bundle server.
    OPAL will check for changes either when triggered a webhook or periodically if configured
    to run a polling task. Checks run one at a time, from the download to the commit and the
    callbacks: each downloads the bundle to the same file. A bundle that was refused is not
    downloaded again while the server answers with its ETag. A bundle is hashed, unpacked and
    committed in a thread, and a check cancelled meanwhile ends once its commit is done. The
    callbacks are then told of that commit by the next check, or by the first load of the next
    leader.

    You can read more on OPA bundles here:
    https://www.openpolicyagent.org/docs/latest/management-bundles/

    Args:
        remote_source_url(str | None): the base address to request the policy from, or the
            bundle's own address with a query string, such as a signed URL (see
            ``fetch_policy_bundle_from_api_source``); with None, each fetch fails and is retried
        local_clone_path(str):  path for the local git to manage policies
        polling_interval(int):  how many seconds need to wait between polling
        token (str, optional):  auth token to include in connections to bundle server.
            Defaults to POLICY_BUNDLE_SERVER_TOKEN.
        token_id (str, optional):  auth token ID to include in connections to bundle server.
            Defaults to POLICY_BUNDLE_SERVER_TOKEN_ID.
        bundle_server_type (PolicyBundleServerType, optional):  the type of bundle server
        max_bundle_bytes (int, optional): the largest bundle downloaded, in bytes; a bigger one
            is refused (PolicyBundleTooLargeError) and not read past the limit. 0 sets no limit.
            Defaults to 1 GiB.
        max_unpacked_bytes (int, optional): the most a bundle may unpack to, in bytes; one that
            unpacks to more is refused (PolicyBundleTooLargeError) before anything of it is
            written. 0 sets no limit. Defaults to 4 GiB.
        max_files (int, optional): the most files, folders and links a bundle may hold, the
            folders on its files' paths included; one that holds more is refused the same way.
            0 sets no limit. Defaults to 100,000.
    """

    def __init__(
        self,
        remote_source_url: str | None,
        local_clone_path: str,
        *,
        polling_interval: int = 0,
        token: str | None = None,
        token_id: str | None = None,
        region: str | None = None,
        bundle_server_type: PolicyBundleServerType | None = None,
        policy_bundle_path: str = ".",
        policy_bundle_git_add_pattern: str = "*",
        max_bundle_bytes: int = DEFAULT_MAX_BUNDLE_BYTES,
        max_unpacked_bytes: int = DEFAULT_MAX_UNPACKED_BYTES,
        max_files: int = DEFAULT_MAX_FILES,
    ) -> None:
        super().__init__(
            remote_source_url=remote_source_url,
            local_clone_path=local_clone_path,
            polling_interval=polling_interval,
        )
        self.token = token
        self.token_id = token_id
        self.server_type = bundle_server_type
        self.region = region
        self.bundle_hash: BundleHash | None = None
        self.etag: BundleHash | None = None
        # The ETag of the bundle that was refused last, and its error's type and message.
        self._refused: tuple[BundleHash, type[PolicyBundleRefusedError], str] | None = None
        self.tmp_bundle_path = Path(policy_bundle_path)
        self.max_bundle_bytes = max_bundle_bytes
        self.policy_bundle_git_add_pattern = policy_bundle_git_add_pattern
        self.tar_to_git = TarFileToLocalGitExtractor(
            self.local_clone_path,
            self.tmp_bundle_path,
            self.policy_bundle_git_add_pattern,
            max_unpacked_bytes=max_unpacked_bytes,
            max_files=max_files,
        )

    @override
    async def get_initial_policy_state_from_remote(self) -> None:
        """Commits the bundle to the local repo, retrying until it can; a check waits until it has.

        A failed attempt is retried after 5 seconds. A bundle over a limit
        is fetched again after 5 seconds the first time, and after twice
        the last such wait each time after, up to 5 minutes. A repo
        that a restart finds gets a commit only if the bundle differs from
        its last commit; the callbacks are told of what changed since the
        commit they were last told of.
        """
        async with self._update_lock:
            await self._apply_initial_bundle()
            try:
                await self._tell_of_new_policy()
            except Exception:
                logger.exception(
                    "Loaded the policy bundle, but could not tell the clients what changed; "
                    "the next check tells them"
                )

    async def _apply_initial_bundle(self) -> None:
        too_large_wait = 0
        while True:
            applied_versions = (self.etag, self.bundle_hash)
            try:
                (
                    _tmp_bundle_path,
                    _prev_version,
                    current_hash,
                ) = await self.fetch_policy_bundle_from_api_source(
                    self.remote_source_url, self.token
                )
                self.local_git = await self._commit_bundle(
                    self.tar_to_git.create_local_git, f"new version {current_hash}"
                )
            except PolicyBundleTooLargeError as error:
                self.etag, self.bundle_hash = applied_versions
                too_large_wait = min(
                    2 * too_large_wait or _INITIAL_RETRY_SECONDS,
                    _TOO_LARGE_MAX_WAIT_SECONDS,
                )
                # An expected refusal: one line, no traceback.
                logger.error(  # noqa: TRY400
                    "{error}; fetching it again in {seconds} seconds",
                    error=str(error),
                    seconds=too_large_wait,
                )
                await asyncio.sleep(too_large_wait)
            except Exception:
                self.etag, self.bundle_hash = applied_versions
                logger.exception("Failed to load initial policy from remote API bundle server")
                await asyncio.sleep(_INITIAL_RETRY_SECONDS)
            else:
                return

    async def api_update_policy(
        self,
    ) -> tuple[bool, str | None, str | None, Commit | None, Commit | None]:
        """Fetches the bundle, and commits it.

        It is committed if it is new and its files differ from the last commit's.

        When the fetch or the commit fails, or the bundle is refused, it
        raises, and the ETag or hash that the fetch recorded for the bundle is
        put back: the last policy stays served, and the next check asks for
        the bundle again.
        """
        applied_versions = (self.etag, self.bundle_hash)
        (
            tmp_bundle_path,
            prev_version,
            current_hash,
        ) = await self.fetch_policy_bundle_from_api_source(self.remote_source_url, self.token)
        if not tmp_bundle_path:
            return False, None, current_hash, None, None
        try:
            (
                self.local_git,
                prev_commit,
                new_commit,
            ) = await self._commit_bundle(
                self.tar_to_git.extract_bundle_to_local_git, f"new version {current_hash}"
            )
        except BaseException:  # a check that is cancelled too
            self.etag, self.bundle_hash = applied_versions
            raise
        if new_commit is None:
            return False, None, current_hash, None, None
        return True, prev_version, current_hash, prev_commit, new_commit

    async def _commit_bundle[R](self, commit: Callable[[str], R], commit_msg: str) -> R:
        """Runs ``commit``, which unpacks the downloaded bundle and commits it, in a thread.

        Raises:
            PolicyBundleRefusedError: the bundle is damaged, unsafe or empty.
            PolicyBundleTooLargeError: the bundle unpacks to more than ``max_unpacked_bytes``
                or holds more than ``max_files``; nothing of it was written.
        """
        await self._read_told()
        try:
            return await run_to_its_end(partial(commit, commit_msg))
        except BundleOverLimitError as error:
            raise self._refuse(self.etag, PolicyBundleTooLargeError, str(error)) from error
        except _UNUSABLE_BUNDLE as error:
            reason = f"cannot be applied ({describe_error(error)})"
            raise self._refuse(self.etag, PolicyBundleRefusedError, reason) from error

    def _refuse(
        self, etag: BundleHash | None, error_type: type[PolicyBundleRefusedError], reason: str
    ) -> PolicyBundleRefusedError:
        """The error of a refused bundle, which no later fetch downloads when it has an ETag."""
        message = (
            f"The policy bundle at {redact_url(str(self.remote_source_url))} {reason}: "
            "it is refused, and the last policy stays served"
        )
        if etag is not None and etag:
            self._refused = (etag, error_type, message)
        return error_type(message)

    def build_auth_headers(
        self, token: str | None = None, path: str | None = None
    ) -> dict[str, str]:
        """The headers that authenticate a request of ``path`` to the bundle server.

        Args:
            token (str, optional): the token of the bundle server.
            path (str, optional): the bundle's file name, which follows the server's address
                in the URL requested, unless that address names it already (see
                ``fetch_policy_bundle_from_api_source``). An AWS S3 server's signature covers
                the path and the query string of that URL.

        Raises:
            TypeError: an AWS S3 server's signature lacks the path, the region or the
                server's address.
        """
        # if it's a simple HTTP server with a bearer token
        if self.server_type == PolicyBundleServerType.HTTP and token is not None:
            return tuple_to_dict(get_authorization_header(token))
        # if it's an AWS s3 server and we have the token and it's id -
        if (
            self.server_type == PolicyBundleServerType.AWS_S3
            and token is not None
            and self.token_id is not None
        ):
            if path is None:
                msg = "An AWS S3 bundle server's signature needs the path of the bundle"
                raise TypeError(msg)
            if self.remote_source_url is None:
                msg = (
                    "An AWS S3 bundle server's signature needs the bundle server's "
                    "address: set POLICY_BUNDLE_URL"
                )
                raise TypeError(msg)
            if self.region is None:
                msg = (
                    "An AWS S3 bundle server's signature needs its region: "
                    "set POLICY_BUNDLE_SERVER_AWS_REGION"
                )
                raise TypeError(msg)
            requested = urlsplit(_bundle_url(self.remote_source_url, path))
            return build_aws_rest_auth_headers(
                self.token_id,
                token,
                requested.netloc,
                requested.path,
                self.region,
                query=requested.query,
            )
        return {}

    async def fetch_policy_bundle_from_api_source(
        self, url: str | None, token: str | None
    ) -> FetchResult:
        """Fetches the bundle. May throw, in which case the caller logs it and tries again.

        Checks that the bundle file isn't the same with Etag, if server doesn't
        have Etag it checks it with hash on the bundle file. A bundle with the
        Etag of the one that was refused last is refused again, not downloaded.

        The bundle is requested from ``url/bundle.tar.gz``. A ``url`` with a query string
        whose path ends in ``/bundle.tar.gz`` already, such as a signed URL of a storage
        service, is requested as written, its query string kept at its end. An AWS S3 server
        gets the path in the form that OPAL's signature covers. The request has no
        Content-Type, which a signature may cover.

        Read more on Etag here:
        https://developer.mozilla.org/en-US/docs/Web/HTTP/Headers/ETag

        Args:
            url(str | None): the base address to request the bundle.tar.gz file from, or
                the bundle's own address with a query string
            token (str, optional): Auth token to include in connections to OPAL server.
                Defaults to POLICY_BUNDLE_SERVER_TOKEN.

        Returns:
            Path: path to the bundle file that we just downloaded from the remote API source
                (False when there is no new bundle)
            BundleHash: previous bundle hash on None if this is the initial bundle file
            BundleHash: current bundle hash

        With a token, the session has no ``trust_env``, which would also read ``~/.netrc`` for the
        bundle server's host and refuse the request when it has credentials there beside the
        Authorization header. Each URL requested, a redirect's too, takes the proxy that the
        environment gives it, as ``trust_env`` takes it (see ``get_through_env_proxy``). Without
        a token, ``trust_env`` sends the netrc file's credentials for the server's host, as before.
        """
        path = _BUNDLE_FILE_NAME

        auth_headers = self.build_auth_headers(token=token, path=path)
        etag_headers = (
            {"ETag": self.etag, "If-None-Match": self.etag}
            if self.etag is not None and self.etag
            else {}
        )

        full_url = _bundle_url(url, path)
        requested_url = _as_written(full_url) if full_url == url else full_url
        if self.server_type == PolicyBundleServerType.AWS_S3 and auth_headers:
            requested_url = _with_signed_path(requested_url)
        headers = {**auth_headers, **etag_headers}

        async with (
            aiohttp.ClientSession(trust_env="Authorization" not in auth_headers) as session,
            await get_through_env_proxy(session, requested_url, headers) as response,
        ):
            _raise_if_not_found(response, full_url)
            if response.status == status.HTTP_304_NOT_MODIFIED:
                logger.info(
                    "Not modified at: {now}",
                    now=datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S"),
                )
                return False, None, self.etag

            # may throw ValueError
            await throw_if_bad_status_code(
                response, expected=[status.HTTP_200_OK], logger=logger, log_level="DEBUG"
            )
            current_etag = response.headers.get("ETag", None)
            if self._refused is not None and current_etag == self._refused[0]:
                _etag, error_type, message = self._refused
                raise error_type(message)
            tmp_file_path = self.tmp_bundle_path
            await self._download(response, tmp_file_path)

            if current_etag is None or not current_etag:
                logger.info("Etag is turned off, you may want to turn it on at your bundle server")
                current_bundle_hash = await run_sync(hash_file, tmp_file_path)
                logger.info("Bundle hash is {hash}", hash=current_bundle_hash)
                if self.bundle_hash == current_bundle_hash:
                    logger.info("No new bundle, hash is: {hash}", hash=current_bundle_hash)
                    return False, None, current_bundle_hash
                logger.info("New bundle found, hash is: {hash}", hash=current_bundle_hash)
                prev_bundle_hash = self.bundle_hash
                self.bundle_hash = current_bundle_hash
                # The ETag, if any, is that of an earlier bundle.
                self.etag = None
                return tmp_file_path, prev_bundle_hash, current_bundle_hash
            if self.etag == current_etag:  # validate against bad etag implementation
                logger.info("No new bundle, hash is: {hash}", hash=current_etag)
                return False, None, current_etag
            prev_etag = self.etag
            self.etag = current_etag
            # The hash, if any, is that of an earlier bundle.
            self.bundle_hash = None
            return tmp_file_path, prev_etag, current_etag

    async def _download(self, response: aiohttp.ClientResponse, path: Path) -> None:
        """Writes the response's body to ``path``, in chunks, up to ``max_bundle_bytes``.

        Raises:
            PolicyBundleTooLargeError: the response says, or turns out to hold, more
                than ``max_bundle_bytes``; nothing past the limit is read, and
                no partial file is left at ``path``.
        """
        limit = self.max_bundle_bytes
        if limit and response.content_length is not None and response.content_length > limit:
            raise self._over_max_bytes(response)
        try:
            with path.open("wb") as file:
                await self._write_chunks(response, file, limit)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                path.unlink()  # noqa: ASYNC240  # a local file, removed once
            raise

    async def _write_chunks(
        self, response: aiohttp.ClientResponse, file: IO[bytes], limit: int
    ) -> None:
        """Writes the response's body to ``file``, in chunks, up to ``limit`` bytes (0: none).

        Raises:
            PolicyBundleTooLargeError: the body holds more than ``limit`` bytes; nothing
                past the limit is read.
        """
        written = 0
        async for chunk in response.content.iter_chunked(_DOWNLOAD_CHUNK_BYTES):
            written += len(chunk)
            if limit and written > limit:
                raise self._over_max_bytes(response)
            file.write(chunk)

    def _over_max_bytes(self, response: aiohttp.ClientResponse) -> PolicyBundleRefusedError:
        reason = f"is over {self.max_bundle_bytes} bytes (POLICY_BUNDLE_MAX_BYTES)"
        return self._refuse(response.headers.get("ETag"), PolicyBundleTooLargeError, reason)

    @override
    async def _check_for_changes(self) -> None:
        """Send an api check to the remote.

        The callbacks are then told of a new bundle's commit, or of one they
        do not know yet.
        """
        logger.info(
            "Fetching changes from remote: '{remote}'",
            remote=redact_url(str(self.remote_source_url)),
        )
        (
            has_changes,
            prev,
            latest,
            _prev_commit,
            _new_commit,
        ) = await self.api_update_policy()
        if not has_changes:
            logger.info("No new version: current hash is: {head}", head=latest)
        else:
            logger.info(
                "Found new version: old version hash was '{prev_head}', "
                "new version hash is '{new_head}'",
                prev_head=prev,
                new_head=latest,
            )
        await self._tell_of_new_policy()


def _bundle_url(url: str | None, file_name: str) -> str:
    """The URL that requests the bundle ``file_name`` from the bundle server at ``url``.

    It is ``url/file_name``. A ``url`` with a query string whose path ends in ``/file_name``
    already, as a signed URL of a storage service does, is returned as written: its query
    string, which can hold the signature, stays at its end. Every other ``url`` keeps the
    form it has always had, a query string included (``?path=policies`` becomes
    ``?path=policies/bundle.tar.gz``), and so does one ``urlsplit`` cannot read, which the
    HTTP client then refuses.
    """
    if url is not None:
        try:
            parts = urlsplit(url)
        except ValueError:  # the HTTP client refuses such a URL, as it always has
            return f"{url}/{file_name}"
        if parts.query and parts.path.endswith(f"/{file_name}"):
            return url
    return f"{url}/{file_name}"


def _as_written(url: str) -> URL | str:
    """``url`` in the form that the HTTP client requests without changing its percent-encoding.

    In a string, the client changes some of it, such as ``%2F`` in a query to ``/``, and a
    service that signs a URL's text then refuses the request. A ``url`` that holds a character
    to encode, or that the client cannot read, stays a string: the client encodes the first, and
    refuses the second with its own error.
    """
    if _ENCODED_URL.fullmatch(url) is None:
        return url
    try:
        URL(url)
    except ValueError:
        return url
    return URL(url, encoded=True)


def _with_signed_path(url: URL | str) -> URL | str:
    """``url`` with its path in the form that OPAL's AWS S3 signature covers.

    S3 brings the path of a request to that form before it checks the signature. A server with
    S3's API that checks the path as it came needs it in the request too. A ``url`` that the
    HTTP client cannot read is returned as it is, for the client to refuse with its own error.
    """
    path = aws_canonical_path(urlsplit(str(url)).path)
    try:
        return URL(url).with_path(path, encoded=True, keep_query=True)
    except ValueError:
        return url


def _raise_if_not_found(response: aiohttp.ClientResponse, full_url: str) -> None:
    """Raise when the bundle server answers ``full_url`` with 404 Not Found.

    Raises:
        HTTPException: the server answered 404.
    """
    if response.status == status.HTTP_404_NOT_FOUND:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"requested url not found: {redact_url(full_url)}",
        )
