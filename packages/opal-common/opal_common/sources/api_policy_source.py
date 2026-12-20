import asyncio
import contextlib
from collections.abc import Callable  # noqa: TC003  # module_annotations_test evaluates annotations
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import IO, Literal, cast, override
from urllib.parse import urlparse

import aiohttp
import git
from fastapi import status
from fastapi.exceptions import HTTPException
from git.objects import Commit  # noqa: TC002  # inspect.signature evaluates annotations
from opal_common.async_utils import run_sync, run_to_its_end
from opal_common.git_utils.tar_file_to_local_git_extractor import (
    TarFileToLocalGitExtractor,
)
from opal_common.http_utils import redact_url
from opal_common.logger import logger
from opal_common.logging_utils.errors import describe_error
from opal_common.security.bundle_limits import (
    DEFAULT_MAX_FILES,
    DEFAULT_MAX_UNPACKED_BYTES,
    BundleOverLimitError,
)
from opal_common.sources.base_policy_source import BasePolicySource
from opal_common.utils import (
    build_aws_rest_auth_headers,
    get_authorization_header,
    hash_file,
    throw_if_bad_status_code,
    tuple_to_dict,
)
from opal_server.config import PolicyBundleServerType
from tenacity import AsyncRetrying, retry_if_exception
from tenacity.wait import wait_fixed

BundleHash = str
#: The bundle a fetch downloaded (False when there is no new one), the hash or
#: ETag of the bundle before it, and that of the bundle the server has.
FetchResult = tuple[Path | Literal[False], BundleHash | None, BundleHash | None]

#: The largest bundle the source downloads unless told otherwise: 1 GiB.
DEFAULT_MAX_BUNDLE_BYTES = 1024**3
_DOWNLOAD_CHUNK_BYTES = 64 * 1024
#: Seconds the initial load waits after a failure, and after the first refusal
#: of a bundle over a limit.
_INITIAL_RETRY_SECONDS = 5
#: The longest the initial load waits after a bundle over a limit.
_TOO_LARGE_MAX_WAIT_SECONDS = 300
#: The ref of the policy repo at the last commit the clients were told of, for the next leader.
_ANNOUNCED_REF = "refs/opal/announced"


class PolicyBundleTooLargeError(ValueError):
    """The bundle server sent a bundle over a limit: on its size, unpacked size or files.

    It is refused as any bundle the server refuses: the last policy stays served.
    """


def _retry_unless_refused(error: BaseException) -> bool:
    # cancellation and interpreter exits end the retries, and a bundle over
    # the size limit would be refused again
    return isinstance(error, Exception) and not isinstance(error, PolicyBundleTooLargeError)


class ApiPolicySource(BasePolicySource):
    """Watches an OPA-like bundle server for changes.

    It can trigger callbacks when detecting a new bundle.

    Checking for changes is done by sending an HTTP GET request to the remote bundle server.
    OPAL will check for changes either when triggered a webhook or periodically if configured
    to run a polling task. Checks run one at a time, from the download to the commit and the
    callbacks: each downloads the bundle to the same file. A bundle is hashed, unpacked and
    committed in a thread, and a check cancelled meanwhile ends once its commit is done. The
    callbacks are then told of that commit by the next check, or by the first load of the next
    leader: the repo keeps the last commit they were told of.

    You can read more on OPA bundles here:
    https://www.openpolicyagent.org/docs/latest/management-bundles/

    Args:
        remote_source_url(str | None): the base address to request the policy from; with
            None, each fetch fails and is retried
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
        max_files (int, optional): the most files, folders and links a bundle may hold; one that
            holds more is refused the same way. 0 sets no limit. Defaults to 100,000.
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
        self._announced: str | None = None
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
                await self._tell_of_last_commit()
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
        """Fetches the bundle, retrying until the bundle server answers, and commits it.

        It is committed if it is new and its files differ from the last commit's.

        A bundle that is refused, or whose commit fails, raises here with no
        retry: the ETag or hash that the fetch recorded for it is put back,
        the last policy stays served, and the next check fetches the bundle
        again.
        """
        applied_versions = (self.etag, self.bundle_hash)
        retrying = AsyncRetrying(
            wait=wait_fixed(5),
            retry=retry_if_exception(_retry_unless_refused),
            reraise=True,
        )
        fetch_with_retries = retrying.wraps(self._fetch_bundle)
        tmp_bundle_path, prev_version, current_hash = await fetch_with_retries()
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
        except asyncio.CancelledError:
            self.etag, self.bundle_hash = applied_versions
            raise
        except PolicyBundleTooLargeError as error:
            self.etag, self.bundle_hash = applied_versions
            # An expected refusal: one line, no traceback.
            logger.error("{error}", error=str(error))  # noqa: TRY400
            raise
        except Exception:
            self.etag, self.bundle_hash = applied_versions
            logger.exception(
                "Failed to apply policy bundle {version}; the last policy stays "
                "served, and the next check fetches the bundle again",
                version=current_hash,
            )
            raise
        if new_commit is None:
            return False, None, current_hash, None, None
        return True, prev_version, current_hash, prev_commit, new_commit

    async def _commit_bundle[R](self, commit: Callable[[str], R], commit_msg: str) -> R:
        """Runs ``commit``, which unpacks the downloaded bundle and commits it, in a thread.

        Raises:
            PolicyBundleTooLargeError: the bundle unpacks to more than ``max_unpacked_bytes``
                or holds more than ``max_files``; nothing of it was written.
        """
        if self._announced is None:
            self._announced = await run_sync(_announced_commit, self.local_clone_path)
        try:
            return await run_to_its_end(partial(commit, commit_msg))
        except BundleOverLimitError as error:
            raise self._too_large(str(error)) from error

    async def _tell_of_last_commit(self) -> None:
        """Calls the callbacks for what the repo's last commit changed, unless they know of it.

        That is the commit of this check, or one that was left untold: by a check that was
        cancelled, or whose callbacks failed, or by the leader before this one. The first
        commit of a repo changes nothing that the clients have.
        """
        last, told = await run_sync(_last_and_told, self.local_clone_path, self._announced)
        with last.repo:
            if last == told:
                return
            if told is not None:
                logger.info(
                    "Telling the clients of the policy's change from commit {old} to {new}",
                    old=told.hexsha,
                    new=last.hexsha,
                )
                await self._on_new_policy(old=told, new=last)
            self._announced = last.hexsha
            try:
                await run_sync(git.Reference(last.repo, _ANNOUNCED_REF).set_object, last)
            except OSError as error:
                logger.warning(
                    "Could not set {ref} in the policy repo to the commit the clients were told "
                    "of, so the next leader tells them of it again: {error}",
                    ref=_ANNOUNCED_REF,
                    error=error,
                )

    async def _fetch_bundle(self) -> FetchResult:
        """One try of api_update_policy's fetch, which logs its failure."""
        try:
            fetched = await self.fetch_policy_bundle_from_api_source(
                self.remote_source_url, self.token
            )
        except PolicyBundleTooLargeError as error:
            # An expected refusal: one line, no traceback.
            logger.error("{error}", error=str(error))  # noqa: TRY400
            raise
        except Exception:
            logger.exception("Failed to fetch policy from remote API bundle server")
            raise
        return fetched

    def build_auth_headers(
        self, token: str | None = None, path: str | None = None
    ) -> dict[str, str]:
        """The headers that authenticate a request of ``path`` to the bundle server.

        Args:
            token (str, optional): the token of the bundle server.
            path (str, optional): the path of the bundle on the server, which an
                AWS S3 server's signature covers.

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
            split_url = urlparse(self.remote_source_url)
            host = split_url.netloc
            path = split_url.path + "/" + path
            if self.region is None:
                msg = (
                    "An AWS S3 bundle server's signature needs its region: "
                    "set POLICY_BUNDLE_SERVER_AWS_REGION"
                )
                raise TypeError(msg)

            return build_aws_rest_auth_headers(self.token_id, token, host, path, self.region)
        return {}

    async def fetch_policy_bundle_from_api_source(
        self, url: str | None, token: str | None
    ) -> FetchResult:
        """Fetches the bundle. May throw, in which case we retry again.

        Checks that the bundle file isn't the same with Etag, if server doesn't
        have Etag it checks it with hash on the bundle file.

        Read more on Etag here:
        https://developer.mozilla.org/en-US/docs/Web/HTTP/Headers/ETag

        Args:
            url(str | None): the base address to request the bundle.tar.gz file from
            token (str, optional): Auth token to include in connections to OPAL server.
                Defaults to POLICY_BUNDLE_SERVER_TOKEN.

        Returns:
            Path: path to the bundle file that we just downloaded from the remote API source
                (False when there is no new bundle)
            BundleHash: previous bundle hash on None if this is the initial bundle file
            BundleHash: current bundle hash
        """
        path = "bundle.tar.gz"

        auth_headers = self.build_auth_headers(token=token, path=path)
        etag_headers = (
            {"ETag": self.etag, "If-None-Match": self.etag}
            if self.etag is not None and self.etag
            else {}
        )

        full_url = f"{url}/{path}"

        async with aiohttp.ClientSession(
            trust_env=True,
        ) as session:
            try:
                async with session.get(
                    f"{full_url}",
                    headers={
                        "content-type": "application/gzip",
                        **auth_headers,
                        **etag_headers,
                    },
                ) as response:
                    _raise_if_not_found(response, full_url)
                    if response.status == status.HTTP_304_NOT_MODIFIED:
                        logger.info(
                            "Not modified at: {now}",
                            now=datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S"),
                        )
                        return False, None, self.etag

                    # may throw ValueError
                    await throw_if_bad_status_code(
                        response, expected=[status.HTTP_200_OK], logger=logger
                    )
                    current_etag = response.headers.get("ETag", None)
                    tmp_file_path = self.tmp_bundle_path
                    await self._download(response, tmp_file_path)

                    if current_etag is None or not current_etag:
                        logger.info(
                            "Etag is turned off, you may want to turn it on at your bundle server"
                        )
                        current_bundle_hash = await run_sync(hash_file, tmp_file_path)
                        logger.info("Bundle hash is {hash}", hash=current_bundle_hash)
                        if self.bundle_hash == current_bundle_hash:
                            logger.info(
                                "No new bundle, hash is: {hash}",
                                hash=current_bundle_hash,
                            )
                            return False, None, current_bundle_hash
                        logger.info(
                            "New bundle found, hash is: {hash}",
                            hash=current_bundle_hash,
                        )
                        prev_bundle_hash = self.bundle_hash
                        self.bundle_hash = current_bundle_hash
                        # The ETag, if any, is that of an earlier bundle.
                        self.etag = None
                        return (
                            tmp_file_path,
                            prev_bundle_hash,
                            current_bundle_hash,
                        )
                    if self.etag == current_etag:  # validate against bad etag implementation
                        logger.info(
                            "No new bundle, hash is: {hash}",
                            hash=current_etag,
                        )
                        return False, None, current_etag
                    prev_etag = self.etag
                    self.etag = current_etag
                    # The hash, if any, is that of an earlier bundle.
                    self.bundle_hash = None
                    return tmp_file_path, prev_etag, current_etag

            except PolicyBundleTooLargeError:
                raise
            except (aiohttp.ClientError, HTTPException) as e:
                logger.warning("server connection error: {err}", err=describe_error(e))
                raise
            except Exception as e:
                # describe_error's redacted text, without a traceback that could show the URL.
                logger.error(  # noqa: TRY400
                    "unexpected server connection error: {err}", err=describe_error(e)
                )
                raise

    async def _download(self, response: aiohttp.ClientResponse, path: Path) -> None:
        """Writes the response's body to ``path``, in chunks, up to ``max_bundle_bytes``.

        Raises:
            PolicyBundleTooLargeError: the response says, or turns out to hold, more
                than ``max_bundle_bytes``; nothing past the limit is read, and
                no partial file is left at ``path``.
        """
        limit = self.max_bundle_bytes
        if limit and response.content_length is not None and response.content_length > limit:
            raise self._too_large(_over_bytes(limit))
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
                raise self._too_large(_over_bytes(limit))
            file.write(chunk)

    def _too_large(self, reason: str) -> PolicyBundleTooLargeError:
        return PolicyBundleTooLargeError(
            f"The policy bundle at {redact_url(str(self.remote_source_url))} {reason}: "
            "it is refused, and the last policy stays served"
        )

    @override
    async def _check_for_changes(self) -> None:
        """Send an api check to the remote.

        If after the request the watcher detects new bundle, it will
        call the callbacks registered with _on_new_policy(). So it does
        for a commit they were not told of.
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
        await self._tell_of_last_commit()


def _announced_commit(clone_path: str) -> str | None:
    """The hash of the commit the clients were last told of, None for a repo with no commit.

    For a repo that does not say, one that an earlier release made, it is the last commit.
    """
    repo = TarFileToLocalGitExtractor.is_git_repo(clone_path)
    if repo is None:
        return None
    with repo:
        for ref in (git.Reference(repo, _ANNOUNCED_REF), repo.head):
            if ref.is_valid():
                return str(ref.commit.hexsha)
    return None


def _last_and_told(clone_path: str, told: str | None) -> tuple[Commit, Commit | None]:
    """The last commit of the repo at ``clone_path``, and the one whose hash is ``told``."""
    repo = git.Repo(clone_path)
    # GitPython builds HEAD's commit with property(), which leaves it untyped.
    last = cast("Commit", repo.head.commit)
    return last, repo.commit(told) if told is not None else None


def _over_bytes(limit: int) -> str:
    return f"is over {limit} bytes (POLICY_BUNDLE_MAX_BYTES)"


def _raise_if_not_found(response: aiohttp.ClientResponse, full_url: str) -> None:
    """Raise when the bundle server answers ``full_url`` with 404 Not Found.

    Raises:
        HTTPException: the server answered 404, which is logged.
    """
    if response.status == status.HTTP_404_NOT_FOUND:
        logger.warning(
            "requested url not found: {full_url}",
            full_url=redact_url(full_url),
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"requested url not found: {redact_url(full_url)}",
        )
