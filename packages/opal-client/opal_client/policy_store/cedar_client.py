import asyncio
import json
from typing import cast, override
from urllib.parse import quote_plus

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
    affects_transaction,
    fail_silently,
    proxy_response_unless_invalid,
    should_ignore_path,
)
from opal_client.policy_store.schemas import PolicyStoreAuth
from opal_common.logging_utils.errors import describe_error
from opal_common.schemas.policy import (
    PolicyBundle,  # noqa: TC002  # store method annotations are evaluated at runtime
)
from opal_common.schemas.store import StoreTransaction, TransactionType
from opal_common.start_refusal import refuse_to_start
from tenacity import retry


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
        self._lock = asyncio.Lock()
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

        logger.info(f"Authentication mode for policy store: {auth_type}")

    async def _get_auth_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self._auth_type == PolicyStoreAuth.TOKEN and self._token is not None:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    @override
    @affects_transaction
    @retry(**RETRY_CONFIG)
    async def set_policy(
        self,
        policy_id: str,
        policy_code: str,
        transaction_id: str | None = None,
    ) -> Response | None:
        # ignore explicitly configured paths
        if should_ignore_path(policy_id, opal_client_config.POLICY_STORE_POLICY_PATHS_TO_IGNORE):
            logger.info(
                f"Ignoring setting policy - {policy_id}, set in "
                "POLICY_STORE_POLICY_PATHS_TO_IGNORE."
            )
            return None
        async with aiohttp.ClientSession(
            trust_env=True,
        ) as session:
            try:
                headers = await self._get_auth_headers()
                async with session.put(
                    f"{self._cedar_url}/policies/{quote_plus(policy_id)}",
                    json={
                        "content": policy_code,
                    },
                    headers=headers,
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
    @fail_silently()
    @retry(**RETRY_CONFIG)
    async def get_policy(self, policy_id: str) -> str | None:
        async with aiohttp.ClientSession(
            trust_env=True,
        ) as session:
            try:
                headers = await self._get_auth_headers()

                async with session.get(
                    f"{self._cedar_url}/policies/{quote_plus(policy_id)}",
                    headers=headers,
                ) as cedar_response:
                    result = await cedar_response.json()
                    # read as from OPA's reply: the module's text in result.raw
                    return cast("str | None", result.get("result", {}).get("raw", None))
            except aiohttp.ClientError as e:
                logger.warning("Cedar Agent connection error: {err}", err=describe_error(e))
                raise

    @fail_silently()
    @retry(**RETRY_CONFIG)
    async def get_policies(self) -> dict[str, str] | None:
        """Return the policies in cedar-agent by id."""
        async with aiohttp.ClientSession(
            trust_env=True,
        ) as session:
            try:
                headers = await self._get_auth_headers()

                async with session.get(
                    f"{self._cedar_url}/policies", headers=headers
                ) as cedar_response:
                    result = await cedar_response.json()
                    return {policy["id"]: policy["content"] for policy in result}
            except aiohttp.ClientError as e:
                logger.warning("Cedar Agent connection error: {err}", err=describe_error(e))
                raise

    @override
    @affects_transaction
    @retry(**RETRY_CONFIG)
    async def delete_policy(
        self, policy_id: str, transaction_id: str | None = None
    ) -> Response | None:
        # ignore explicitly configured paths
        if should_ignore_path(policy_id, opal_client_config.POLICY_STORE_POLICY_PATHS_TO_IGNORE):
            logger.info(
                f"Ignoring deleting policy - {policy_id}, set in "
                "POLICY_STORE_POLICY_PATHS_TO_IGNORE."
            )
            return None

        async with aiohttp.ClientSession(
            trust_env=True,
        ) as session:
            try:
                headers = await self._get_auth_headers()

                async with session.delete(
                    f"{self._cedar_url}/policies/{quote_plus(policy_id)}",
                    headers=headers,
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
    @retry(**RETRY_CONFIG)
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
            logger.warning(
                "OPAL client was instructed to put something that is not a list on Cedar. "
                "This will probably not work."
            )

        async with aiohttp.ClientSession(
            trust_env=True,
        ) as session:
            try:
                headers = await self._get_auth_headers()
                async with session.put(
                    f"{self._cedar_url}/data",
                    json=policy_data,
                    headers=headers,
                ) as cedar_response:
                    return await proxy_response_unless_invalid(
                        cedar_response,
                        accepted_status_codes=[
                            status.HTTP_200_OK,
                            status.HTTP_204_NO_CONTENT,
                            status.HTTP_304_NOT_MODIFIED,
                        ],
                    )
            except aiohttp.ClientError as e:
                logger.warning("Cedar Agent connection error: {err}", err=describe_error(e))
                raise

    @override
    @affects_transaction
    @retry(**RETRY_CONFIG)
    async def delete_policy_data(
        self, path: str = "", transaction_id: str | None = None
    ) -> Response:
        if path != "":
            msg = "Cedar can only change the entire data structure at once."
            raise ValueError(msg)

        async with aiohttp.ClientSession(
            trust_env=True,
        ) as session:
            try:
                headers = await self._get_auth_headers()

                async with session.delete(
                    f"{self._cedar_url}/data", headers=headers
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
    @fail_silently()
    @retry(**RETRY_CONFIG)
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
            headers = await self._get_auth_headers()

            async with (
                aiohttp.ClientSession(
                    trust_env=True,
                ) as session,
                session.get(f"{self._cedar_url}/data", headers=headers) as cedar_response,
            ):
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
        return self._had_successful_policy_transaction and (
            self._data_updater_disabled or self._had_successful_data_transaction
        )

    @override
    async def is_policy_ready(self) -> bool:
        return self._had_successful_policy_transaction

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
        await writer.write(json.dumps({"policies": policies, "data": data}, default=str))  # ty: ignore[missing-attribute]  # aiofiles has no type stubs

    @override
    async def full_import(self, reader: AsyncTextIOWrapper) -> None:
        import_data = json.loads(await reader.read())  # ty: ignore[missing-attribute]  # aiofiles has no type stubs

        for policy_id, raw in import_data["policies"].items():
            await self.set_policy(policy_id=policy_id, policy_code=raw)

        await self.set_policy_data(import_data["data"])

    @override
    async def get_policy_version(self) -> str | None:
        return self._policy_version

    @override
    @affects_transaction
    async def set_policies(self, bundle: PolicyBundle, transaction_id: str | None = None) -> None:
        for policy in bundle.policy_modules:
            await self.set_policy(policy.path, policy.rego)

        deleted_modules: list[str] | set[str] = []

        if bundle.old_hash is None:
            stored = await self.get_policies()
            deleted_modules = set(stored.keys()) - {  # ty: ignore[missing-union-attribute]  # None fails here as before
                policy.path for policy in bundle.policy_modules
            }
        elif bundle.deleted_files is not None:
            deleted_modules = [str(module) for module in bundle.deleted_files.policy_modules]

        for module_id in deleted_modules:
            await self.delete_policy(policy_id=module_id)
        self._policy_version = bundle.hash
