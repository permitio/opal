import asyncio
import contextlib
from pathlib import Path
from typing import TYPE_CHECKING, Any

import aiohttp
from fastapi import HTTPException, status
from opal_client.config import opal_client_config
from opal_common.config import opal_common_config
from opal_common.http_utils import (
    FetchCertificateError,
    FetchedResponseTooLargeError,
    certificate_failure,
    get_through_env_proxy,
    read_limited_json,
)
from opal_common.logger import logger
from opal_common.logging_utils.errors import describe_error, describe_validation_error
from opal_common.paths import PathUtils
from opal_common.schemas.policy import DeletedFiles, PolicyBundle
from opal_common.security.sslcontext import get_custom_ssl_context
from opal_common.utils import (
    get_authorization_header,
    throw_if_bad_status_code,
    tuple_to_dict,
)
from pydantic import ValidationError
from tenacity import retry, retry_if_exception

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from opal_client.utils import SslContextKwargs


def _retry_on_fetch_errors(error: BaseException) -> bool:
    # tenacity hands BaseExceptions too: cancellation must end the fetch, a
    # bundle over the size limit would be refused again, and a server
    # certificate that did not verify would fail again
    return isinstance(error, Exception) and not isinstance(
        error, (FetchedResponseTooLargeError, FetchCertificateError)
    )


def force_valid_bundle(bundle: dict[str, Any], log_level: str = "WARNING") -> PolicyBundle:
    """Returns the server's JSON response as a PolicyBundle.

    Args:
        bundle: the response.
        log_level: the level an invalid one is logged at.

    Raises:
        ValidationError: if the response is not a valid bundle (logged without its contents).
    """
    try:
        return PolicyBundle(**bundle)
    except ValidationError as e:
        # Neither the bundle nor str(e) - both carry the policy and data contents.
        logger.log(
            log_level, "server returned invalid bundle: {err}", err=describe_validation_error(e)
        )
        raise


def _part_under(bundle: PolicyBundle, directories: list[str]) -> PolicyBundle:
    """The files under the directories, of a bundle of the whole policy repo."""
    roots = {Path(directory.removeprefix("/")) for directory in directories}

    def is_under(file: str | Path) -> bool:
        return PathUtils.is_child_of_directories(Path(file), roots)

    def is_data_under(folder: str | Path) -> bool:
        # a bundle names a data file by the folder that it is in
        return is_under(Path(folder) / "data.json")

    deleted = bundle.deleted_files or DeletedFiles()
    return PolicyBundle(
        manifest=[file for file in bundle.manifest if is_under(file)],
        hash=bundle.hash,
        old_hash=bundle.old_hash,
        data_modules=[module for module in bundle.data_modules if is_data_under(module.path)],
        policy_modules=[module for module in bundle.policy_modules if is_under(module.path)],
        deleted_files=DeletedFiles(
            data_modules=[folder for folder in deleted.data_modules if is_data_under(folder)],
            policy_modules=[file for file in deleted.policy_modules if is_under(file)],
        ),
    )


class PolicyFetcher:
    """Fetches policy from backend."""

    def __init__(self, backend_url: str | None = None, token: str | None = None) -> None:
        """Sets the server and token the policy is fetched with.

        Args:
            backend_url: Defaults to opal_client_config.SERVER_URL.
            token: Defaults to opal_client_config.CLIENT_TOKEN.
        """
        self._token = token or opal_client_config.CLIENT_TOKEN
        self._backend_url = backend_url or opal_client_config.SERVER_URL
        self._auth_headers = tuple_to_dict(get_authorization_header(self._token))

        self._retry_config = opal_client_config.POLICY_UPDATER_CONN_RETRY.toTenacityConfig()
        self._retry_config["reraise"] = True  # This is currently not configurable
        self._retry_config["retry"] = retry_if_exception(_retry_on_fetch_errors)
        self._retry_config["sleep"] = self._wait_for_attempt
        # Set when the server has something new since the last attempt began
        self._has_news = asyncio.Event()

        scope_id = opal_client_config.SCOPE_ID

        # The directories of a scope's policy are the scope's own, whatever the request names
        self._server_reads_directories = scope_id == "default"
        if scope_id != "default":
            self._policy_endpoint_url = f"{self._backend_url}/scopes/{scope_id}/policy"
        else:
            self._policy_endpoint_url = f"{self._backend_url}/policy"

        # custom SSL context (for self-signed certificates)
        self._custom_ssl_context = get_custom_ssl_context()
        self._ssl_context_kwargs: SslContextKwargs = (
            {"ssl": self._custom_ssl_context} if self._custom_ssl_context is not None else {}
        )

    @property
    def policy_endpoint_url(self) -> str:
        """The URL of the server's policy endpoint (the scope's, with a scope id)."""
        return self._policy_endpoint_url

    def attempt_now(self) -> None:
        """Has a fetch that is under way make its next attempt at once, without the wait before it.

        For when the server says that there is something new: what failed until now, such as a
        scope that was not stored, may work.
        """
        self._has_news.set()

    async def _wait_for_attempt(self, seconds: float) -> None:
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(seconds):
                await self._has_news.wait()

    async def fetch_policy_bundle(
        self,
        directories: list[str] = ["."],  # noqa: B006  # public default, never mutated
        base_hash: str | None = None,
    ) -> PolicyBundle:
        """Fetches the policy bundle, retrying as OPAL_POLICY_UPDATER_CONN_RETRY says.

        Args:
            directories: the policy repo directories the bundle holds.
            base_hash: the hash of the bundle the client has, for a bundle of the changes since.

        Returns:
            The bundle.
        """
        # A new one: it belongs to the event loop it was awaited in
        self._has_news = asyncio.Event()
        attempter: Callable[..., Awaitable[PolicyBundle]] = retry(**self._retry_config)(
            self._fetch_policy_bundle
        )
        try:
            return await attempter(directories=directories, base_hash=base_hash)
        except Exception as err:
            logger.warning(
                "Failed all attempts to fetch bundle, got error: {err}",
                err=describe_error(err),
            )
            raise

    async def fetch_policy_bundle_once(
        self, directories: list[str], base_hash: str | None = None
    ) -> PolicyBundle:
        """Fetches the policy bundle with one request, and logs its failure at INFO.

        For a caller that makes the fetch again itself.

        Args:
            directories: the policy repo directories the bundle holds.
            base_hash: the hash of the bundle the client has, for a bundle of the changes since.

        Returns:
            The bundle.
        """
        return await self._fetch_policy_bundle(
            directories=directories, base_hash=base_hash, failure_level="INFO"
        )

    async def _fetch_policy_bundle(
        self,
        directories: list[str],
        base_hash: str | None = None,
        failure_level: str = "WARNING",
    ) -> PolicyBundle:
        """Fetches the bundle.

        May throw, in which case we retry again.

        The server answers 404 for all the directories when the policy repo lacks one of them. The
        files of the others are then taken from a bundle of the whole repo. A diff of the whole
        repo also names the deleted files of a directory that is gone.
        """
        self._has_news.clear()
        try:
            return await self._request_bundle(directories, base_hash, failure_level)
        except HTTPException:
            if not self._server_reads_directories or len(directories) == 1:
                raise
            logger.info("Taking the policy of the paths that are there from the whole policy repo")
            whole = await self._request_bundle(["."], base_hash, failure_level)
            bundle = _part_under(whole, directories)
            if (
                bundle.policy_modules
                or bundle.data_modules
                or await self._has_any(directories, whole.hash)
            ):
                return bundle
            raise

    async def _has_any(self, directories: list[str], commit_hash: str) -> bool:
        """Whether the policy repo has one of the directories.

        Asks for what changed in each since the newest commit: nothing, or a 404.
        """
        for directory in directories:
            with contextlib.suppress(HTTPException):
                await self._request_bundle([directory], commit_hash, "INFO")
                return True
        return False

    async def _request_bundle(
        self, directories: list[str], base_hash: str | None, failure_level: str
    ) -> PolicyBundle:
        """Makes one request for the bundle.

        Raises:
            HTTPException: the server answered 404.

        The session has no ``trust_env``, which would also read ``~/.netrc`` for the server's host
        and refuse the request when it has credentials there beside the Authorization header. Each
        URL requested takes the proxy that the environment gives it, as ``trust_env`` takes it
        (see ``get_through_env_proxy``).
        """
        params = {"path": directories}
        if base_hash is not None:
            params["base_hash"] = base_hash
        async with aiohttp.ClientSession() as session:
            logger.info(
                "Fetching policy bundle from {url}",
                url=self._policy_endpoint_url,
            )
            try:
                async with await get_through_env_proxy(
                    session,
                    self._policy_endpoint_url,
                    {"content-type": "text/plain", **self._auth_headers},
                    params=params,
                    **self._ssl_context_kwargs,
                ) as response:
                    if response.status == status.HTTP_404_NOT_FOUND:
                        not_found = (
                            f"the server has no policy at {self._policy_endpoint_url} "
                            f"for paths {directories}: a scope it does not store, "
                            "or paths not in the policy repo"
                        )
                        logger.log(failure_level, "{reason}", reason=not_found)
                        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=not_found)

                    # may throw UnexpectedStatusError
                    await throw_if_bad_status_code(
                        response,
                        expected=[status.HTTP_200_OK],
                        logger=logger,
                        log_level=failure_level,
                    )

                    # may throw Validation Error
                    try:
                        bundle = await read_limited_json(
                            response,
                            self._policy_endpoint_url,
                            opal_common_config.HTTP_FETCHER_MAX_RESPONSE_BYTES,
                        )
                    except FetchedResponseTooLargeError as e:
                        logger.log(failure_level, "{error}", error=str(e))
                        raise
                    bundle = force_valid_bundle(bundle, log_level=failure_level)
                    logger.info("Fetched valid bundle, id: {id}", id=bundle.hash)

                    return bundle
            except aiohttp.ClientError as e:
                failure = certificate_failure(e, self._policy_endpoint_url)
                if failure is not None:
                    raise failure from e
                logger.log(failure_level, "server connection error: {err}", err=describe_error(e))
                raise
