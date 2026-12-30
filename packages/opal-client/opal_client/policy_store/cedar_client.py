import json
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, cast, override
from urllib.parse import quote

import aiohttp
from aiofiles.threadpool.text import (
    AsyncTextIOWrapper,  # noqa: TC002  # store method annotations are evaluated at runtime
)
from fastapi import Response, status
from opal_client.config import opal_client_config
from opal_client.logger import logger
from opal_client.policy_store.base_policy_store_client import (
    BasePolicyStoreClient,
    JsonableValue,
)
from opal_client.policy_store.liveness_probe import LivenessProbeMixin
from opal_client.policy_store.opa_client import (
    RETRY_CONFIG,
    _error_reply_detail,
    _refuse_other_statuses,
    _RetryConfig,
    affects_transaction,
    proxy_response_unless_invalid,
    should_ignore_path,
)
from opal_client.policy_store.schemas import PolicyStoreAuth
from opal_client.update_retry import store_may_recover
from opal_common.http_utils import ProxyOptions, UnexpectedStatusError, env_proxy_options
from opal_common.logging_utils.errors import describe_error
from opal_common.schemas.policy import (
    PolicyBundle,  # noqa: TC002  # store method annotations are evaluated at runtime
)
from opal_common.schemas.store import StoreTransaction, TransactionType
from opal_common.start_refusal import refuse_to_start
from tenacity import retry, retry_if_exception

if TYPE_CHECKING:
    from opal_common.schemas.policy import DataModule


#: The attempts of OPAL_POLICY_STORE_CONN_RETRY, for a call that did not reach cedar-agent or that
#: it could not serve then. Any aiohttp.ClientError or OSError counts as not reaching it, a URL
#: that is not valid and a certificate that does not verify too. A call that it refused (a 4xx
#: status but 408, 425 and 429), or that the client could not make (such as for data it cannot
#: encode), would fail again, so it is made once.
_RETRY_CONFIG: _RetryConfig = {
    "wait": RETRY_CONFIG["wait"],
    "stop": RETRY_CONFIG["stop"],
    "retry": retry_if_exception(store_may_recover),
}

#: How many of the data files that cedar-agent does not take the warning names.
_DATA_FILES_NAMED = 10

_WHERE_ENTITIES_COME_FROM = (
    "Set OPAL_DATA_CONFIG_SOURCES on the server to a data source that returns a list of "
    "entities, or set OPAL_DATA_UPDATER_ENABLED=false on the client when there is no data"
)


def _policy_path(policy_id: str) -> str:
    """The policy id as one segment of a URL path, which cedar-agent decodes back to the id.

    Every character but letters, digits and ``_.-~`` is percent-encoded: ``/`` too, as the id is
    one segment, and a space as ``%20``. In a path, ``+`` is a plus sign and not a space, so
    cedar-agent would store ``a b.cedar`` sent as ``a+b.cedar`` under the id ``a+b.cedar``.
    """
    return quote(policy_id, safe="")


def _raise_if_refused(policy_ids: list[str]) -> None:
    if policy_ids:
        msg = f"cedar-agent refused these policies: {', '.join(policy_ids)}"
        raise RuntimeError(msg)


def _agent_reason(body: str) -> object:
    """What cedar-agent's error reply says: its ``description``, else the reply as it is."""
    detail = _error_reply_detail(body)
    if isinstance(detail, dict) and isinstance(detail.get("description"), str):
        return detail["description"]
    return detail


async def _proxy_data_reply(response: aiohttp.ClientResponse) -> Response:
    """cedar-agent's reply to a data update, proxied.

    Raises:
        UnexpectedStatusError: the agent did not take the data. When it refused it, as it would
            again, the message says so, with the agent's reason.
    """
    try:
        return await proxy_response_unless_invalid(
            response,
            accepted_status_codes=[
                status.HTTP_200_OK,
                status.HTTP_204_NO_CONTENT,
                status.HTTP_304_NOT_MODIFIED,
            ],
        )
    except UnexpectedStatusError as error:
        if store_may_recover(error):
            raise
        reason = _agent_reason(await response.text(errors="replace"))
        msg = (
            f"cedar-agent refused the data with status {error.status}, and keeps the data it "
            f"had: {reason}"
        )
        raise UnexpectedStatusError(msg, error.status) from None


def _data_files(modules: list[DataModule]) -> str:
    """The data files of a bundle, by their path in the policy repository."""
    names = [str(PurePosixPath(module.path) / "data.json") for module in modules]
    more = len(names) - _DATA_FILES_NAMED
    listed = ", ".join(names[:_DATA_FILES_NAMED])
    return f"{listed} and {more} more" if more > 0 else listed


class CedarClient(LivenessProbeMixin, BasePolicyStoreClient):
    """Communicates with cedar-agent via its REST API."""

    def __init__(
        self,
        cedar_server_url: str | None = None,
        *,
        cedar_auth_token: str | None = None,
        auth_type: PolicyStoreAuth = PolicyStoreAuth.NONE,
        data_updater_enabled: bool = True,
        policy_updater_enabled: bool = True,
    ) -> None:
        base_url = cedar_server_url or opal_client_config.POLICY_STORE_URL
        self._cedar_url = f"{base_url}/v1"
        self._policy_version: str | None = None
        self._token = cedar_auth_token
        self._auth_type: PolicyStoreAuth = auth_type

        # /ready and /healthy do not wait for an updater that is off
        self._data_updater_disabled = not data_updater_enabled
        self._policy_updater_disabled = not policy_updater_enabled
        self._had_successful_data_transaction = False
        self._had_successful_policy_transaction = False
        self._most_recent_data_transaction: StoreTransaction | None = None
        self._most_recent_policy_transaction: StoreTransaction | None = None

        # `_engine_reachable` defaults to True so /healthy preserves historical
        # behavior; `start_liveness_probe()` runs an initial sample synchronously
        # and overwrites this before the probe loop begins.
        self._engine_reachable: bool = True
        self._init_liveness_probe()

        if auth_type == PolicyStoreAuth.TOKEN:
            if self._token is None:
                logger.error("POLICY_STORE_AUTH_TOKEN can not be empty")
                msg = "required variables for token auth are not set"
                raise TypeError(msg)
        elif auth_type == PolicyStoreAuth.OAUTH:
            msg = "Cedar doesn't support OAuth."
            raise ValueError(msg)
        elif auth_type == PolicyStoreAuth.TLS:
            refuse_to_start(
                "OPAL_POLICY_STORE_AUTH_TYPE=tls does not work with "
                "OPAL_POLICY_STORE_TYPE=CEDAR: cedar-agent takes no client "
                "certificate, so the client would reach it with no credentials. "
                "Set OPAL_POLICY_STORE_AUTH_TYPE to token, with "
                "OPAL_POLICY_STORE_AUTH_TOKEN set to the agent's token, or to none."
            )

        logger.info("Authentication mode for policy store: {}", auth_type)

    async def _get_auth_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self._auth_type == PolicyStoreAuth.TOKEN and self._token is not None:
            # cedar-agent compares the whole header with its token, so no "Bearer" before it
            headers["Authorization"] = self._token
        return headers

    def _session(self) -> aiohttp.ClientSession:
        """A session for a request to cedar-agent with the options of ``_request_options``.

        With token auth, the session has no ``trust_env``, which would also read ``~/.netrc`` for
        the agent's host and refuse the request when it has credentials there beside the
        Authorization header. Without a token, ``trust_env`` sends the netrc file's credentials
        for the agent's host, as before.
        """
        return aiohttp.ClientSession(trust_env=self._auth_type != PolicyStoreAuth.TOKEN)

    async def _request_options(self) -> ProxyOptions:
        """The headers of ``_get_auth_headers`` and the proxy options of a request to cedar-agent.

        With token auth, the session has no ``trust_env``: the proxy is taken from the
        environment, as ``trust_env`` would, with its credentials in a Proxy-Authorization header
        (see ``env_proxy_options``). Without, ``trust_env`` takes it.
        """
        headers = await self._get_auth_headers()
        if self._auth_type == PolicyStoreAuth.TOKEN:
            return await env_proxy_options(self._cedar_url, headers)
        return {"headers": headers, "proxy": None, "proxy_headers": None}

    @override
    @affects_transaction
    @retry(**_RETRY_CONFIG)
    async def set_policy(
        self,
        policy_id: str,
        policy_code: str,
        transaction_id: str | None = None,
    ) -> Response | None:
        # ignore explicitly configured paths
        if should_ignore_path(policy_id, opal_client_config.POLICY_STORE_POLICY_PATHS_TO_IGNORE):
            logger.info(
                "Ignoring setting policy - {}, set in POLICY_STORE_POLICY_PATHS_TO_IGNORE.",
                policy_id,
            )
            return None
        async with self._session() as session:
            try:
                options = await self._request_options()
                async with session.put(
                    f"{self._cedar_url}/policies/{_policy_path(policy_id)}",
                    json={
                        "content": policy_code,
                    },
                    **options,
                ) as cedar_response:
                    return await proxy_response_unless_invalid(
                        cedar_response,
                        accepted_status_codes=[
                            status.HTTP_200_OK,
                            # No point in immediate retry, this means erroneous policy (bad
                            # syntax, duplicated definition, etc)
                            status.HTTP_400_BAD_REQUEST,
                        ],
                    )
            except aiohttp.ClientError as e:
                logger.warning("Cedar Agent connection error: {err}", err=describe_error(e))
                raise

    @override
    @retry(**_RETRY_CONFIG)
    async def get_policy(self, policy_id: str) -> str | None:
        async with self._session() as session:
            try:
                options = await self._request_options()

                async with session.get(
                    f"{self._cedar_url}/policies/{_policy_path(policy_id)}",
                    **options,
                ) as cedar_response:
                    if cedar_response.status == status.HTTP_404_NOT_FOUND:
                        return None
                    await _refuse_other_statuses(cedar_response, [status.HTTP_200_OK])
                    result = await cedar_response.json()
                    # cedar-agent answers with the policy, {"id": ..., "content": ...}
                    return cast("str | None", result.get("content"))
            except aiohttp.ClientError as e:
                logger.warning("Cedar Agent connection error: {err}", err=describe_error(e))
                raise

    @retry(**_RETRY_CONFIG)
    async def get_policies(self) -> dict[str, str]:
        """Return the policies in cedar-agent by id."""
        async with self._session() as session:
            try:
                options = await self._request_options()

                async with session.get(f"{self._cedar_url}/policies", **options) as cedar_response:
                    await _refuse_other_statuses(cedar_response, [status.HTTP_200_OK])
                    result = await cedar_response.json()
                    return {policy["id"]: policy["content"] for policy in result}
            except aiohttp.ClientError as e:
                logger.warning("Cedar Agent connection error: {err}", err=describe_error(e))
                raise

    @override
    @affects_transaction
    @retry(**_RETRY_CONFIG)
    async def delete_policy(
        self, policy_id: str, transaction_id: str | None = None
    ) -> Response | None:
        # ignore explicitly configured paths
        if should_ignore_path(policy_id, opal_client_config.POLICY_STORE_POLICY_PATHS_TO_IGNORE):
            logger.info(
                "Ignoring deleting policy - {}, set in POLICY_STORE_POLICY_PATHS_TO_IGNORE.",
                policy_id,
            )
            return None

        async with self._session() as session:
            try:
                options = await self._request_options()

                async with session.delete(
                    f"{self._cedar_url}/policies/{_policy_path(policy_id)}",
                    **options,
                ) as cedar_response:
                    return await proxy_response_unless_invalid(
                        cedar_response,
                        accepted_status_codes=[
                            status.HTTP_204_NO_CONTENT,
                            status.HTTP_404_NOT_FOUND,
                        ],
                    )
            except aiohttp.ClientError as e:
                logger.warning("Cedar Agent connection error: {err}", err=describe_error(e))
                raise

    @override
    @affects_transaction
    async def set_policy_data(
        self,
        policy_data: JsonableValue,
        path: str = "",
        transaction_id: str | None = None,
    ) -> Response:
        if path != "":
            msg = "Cedar can only change the entire data structure at once."
            raise ValueError(msg)

        if not isinstance(policy_data, list):
            self._warn_not_a_list()
        return await self._put_data(policy_data)

    @retry(**_RETRY_CONFIG)
    async def _put_data(self, policy_data: JsonableValue) -> Response:
        """Replaces all of cedar-agent's data with ``policy_data``."""
        async with self._session() as session:
            try:
                options = await self._request_options()
                async with session.put(
                    f"{self._cedar_url}/data",
                    json=policy_data,
                    **options,
                ) as cedar_response:
                    return await _proxy_data_reply(cedar_response)
            except aiohttp.ClientError as e:
                logger.warning("Cedar Agent connection error: {err}", err=describe_error(e))
                raise

    def _warn_not_a_list(self) -> None:
        """Says why cedar-agent refuses data that is not a list, and what to set instead.

        The server's data when OPAL_DATA_CONFIG_SOURCES is not set is ``{}``: without the data
        updater off, a client with only a policy repository is never ready.
        """
        waits_for_data = not (self._data_updater_disabled or self._had_successful_data_transaction)
        logger.warning(
            "cedar-agent takes data only as a list of entities, and refuses this data, which is "
            "not a list{ready}. A server without OPAL_DATA_CONFIG_SOURCES sends an empty JSON "
            "object as the data. {what_to_do}",
            ready=": the client is not ready until it has saved a data update"
            if waits_for_data
            else "",
            what_to_do=_WHERE_ENTITIES_COME_FROM,
        )

    @override
    @affects_transaction
    @retry(**_RETRY_CONFIG)
    async def delete_policy_data(
        self, path: str = "", transaction_id: str | None = None
    ) -> Response:
        if path != "":
            msg = "Cedar can only change the entire data structure at once."
            raise ValueError(msg)

        async with self._session() as session:
            try:
                options = await self._request_options()

                async with session.delete(f"{self._cedar_url}/data", **options) as cedar_response:
                    return await proxy_response_unless_invalid(
                        cedar_response,
                        accepted_status_codes=[
                            status.HTTP_204_NO_CONTENT,
                            status.HTTP_404_NOT_FOUND,
                        ],
                    )
            except aiohttp.ClientError as e:
                logger.warning("Cedar Agent connection error: {err}", err=describe_error(e))
                raise

    @override
    @retry(**_RETRY_CONFIG)
    async def get_data(self, path: str) -> object:
        """Wraps opa's "GET /data" api that extracts base data documents from opa cache.

        NOTE: opa always returns 200 and empty dict (for valid input) even if the data does
        not exist.

        returns a dict (parsed json).
        """
        if path != "":
            msg = "Cedar can only change the entire data structure at once."
            raise ValueError(msg)
        try:
            options = await self._request_options()

            async with (
                self._session() as session,
                session.get(f"{self._cedar_url}/data", **options) as cedar_response,
            ):
                await _refuse_other_statuses(cedar_response, [status.HTTP_200_OK])
                return await cedar_response.json()
        except aiohttp.ClientError as e:
            logger.warning("Cedar Agent connection error: {err}", err=describe_error(e))
            raise

    @override
    async def log_transaction(self, transaction: StoreTransaction) -> None:
        if transaction.transaction_type == TransactionType.policy:
            self._most_recent_policy_transaction = transaction
            if transaction.success:
                self._had_successful_policy_transaction = True
        elif transaction.transaction_type == TransactionType.data:
            self._most_recent_data_transaction = transaction
            if transaction.success:
                self._had_successful_data_transaction = True

    @override
    async def is_ready(self) -> bool:
        return self._ready

    @property
    def _ready(self) -> bool:
        return self._policy_ready and (
            self._data_updater_disabled or self._had_successful_data_transaction
        )

    @override
    async def is_policy_ready(self) -> bool:
        return self._policy_ready

    @property
    def _policy_ready(self) -> bool:
        return self._policy_updater_disabled or self._had_successful_policy_transaction

    @override
    def forget_ready(self) -> bool:
        was_ready = self._ready
        self._had_successful_policy_transaction = False
        self._had_successful_data_transaction = False
        return was_ready

    @override
    async def is_healthy(self) -> bool:
        policy_healthy = self._policy_updater_disabled or (
            self._most_recent_policy_transaction is not None
            and self._most_recent_policy_transaction.success
        )
        data_healthy = self._data_updater_disabled or (
            self._most_recent_data_transaction is not None
            and self._most_recent_data_transaction.success
        )
        return policy_healthy and data_healthy and self._engine_reachable

    @property
    @override
    def _probe_log_label(self) -> str:
        return "Cedar"

    @override
    async def _probe_engine_reachable(self, session: aiohttp.ClientSession) -> bool:
        """Issue a single GET against the Cedar agent's `/v1/` endpoint.

        Mirrors `CedarRunner.health_check()`'s precedent — cedar-agent
        responds 2xx on `/v1/`. The probe sends no auth headers,
        matching the runner's approach and keeping reachability
        decoupled from auth.
        """
        health_url = f"{self._cedar_url}/"
        async with session.get(health_url) as response:
            return status.HTTP_200_OK <= response.status < status.HTTP_300_MULTIPLE_CHOICES

    @override
    def _set_engine_reachable(self, *, value: bool) -> None:
        self._engine_reachable = value

    @override
    def _get_engine_reachable(self) -> bool:
        return self._engine_reachable

    @override
    async def full_export(self, writer: AsyncTextIOWrapper) -> None:
        policies = await self.get_policies()
        data = await self.get_data("")
        await writer.write(json.dumps({"policies": policies, "data": data}, default=str))

    @override
    async def full_import(self, reader: AsyncTextIOWrapper) -> None:
        import_data = json.loads(await reader.read())

        refused = await self._set_each_policy(import_data["policies"])
        await self.set_policy_data(import_data["data"])
        _raise_if_refused(refused)

    @override
    async def get_policy_version(self) -> str | None:
        return self._policy_version

    @override
    @affects_transaction
    async def set_policies(self, bundle: PolicyBundle, transaction_id: str | None = None) -> None:
        if bundle.data_modules:
            logger.warning(
                "Ignoring the data files of the policy bundle, as cedar-agent takes no data from "
                "the policy repository: {files}. Its entities come only from data updates. "
                "{what_to_do}",
                files=_data_files(bundle.data_modules),
                what_to_do=_WHERE_ENTITIES_COME_FROM,
            )
        refused = await self._set_each_policy(
            {policy.path: policy.rego for policy in bundle.policy_modules}
        )

        deleted_modules: list[str] | set[str] = []

        if bundle.old_hash is None:
            stored = await self.get_policies()
            deleted_modules = set(stored) - {policy.path for policy in bundle.policy_modules}
        elif bundle.deleted_files is not None:
            deleted_modules = [str(module) for module in bundle.deleted_files.policy_modules]

        for module_id in deleted_modules:
            await self.delete_policy(policy_id=module_id)
        # raised after the deletes: what can be applied of the bundle is
        _raise_if_refused(refused)
        self._policy_version = bundle.hash

    async def _set_each_policy(self, policies: dict[str, str]) -> list[str]:
        """Write the policies to cedar-agent, and return the ids of those it refused."""
        refused: list[str] = []
        for policy_id, policy_code in policies.items():
            response = await self.set_policy(policy_id, policy_code)
            if response is not None and response.status_code != status.HTTP_200_OK:
                logger.error(
                    "cedar-agent refused policy {policy_id}. status: {status_code}, body: {body}",
                    policy_id=policy_id,
                    status_code=response.status_code,
                    body=bytes(response.body).decode(),
                )
                refused.append(policy_id)
        return refused
