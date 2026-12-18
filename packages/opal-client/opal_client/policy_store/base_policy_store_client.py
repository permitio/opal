import uuid
from datetime import datetime, timezone
from functools import partial
from inspect import signature
from typing import Any, Dict, List, Optional

from aiofiles.threadpool.text import AsyncTextIOWrapper
from opal_client.logger import logger
from opal_common.logging_utils.errors import describe_error
from opal_common.schemas.data import JsonableValue
from opal_common.schemas.policy import PolicyBundle
from opal_common.schemas.store import RemoteStatus, StoreTransaction
from pydantic import BaseModel


class AbstractPolicyStore:
    """Holds only the interface of a policy store."""

    async def set_policy(
        self, policy_id: str, policy_code: str, transaction_id: Optional[str] = None
    ):
        raise NotImplementedError()

    async def get_policy(self, policy_id: str) -> Optional[str]:
        raise NotImplementedError()

    async def delete_policy(self, policy_id: str, transaction_id: Optional[str] = None):
        raise NotImplementedError()

    async def get_policy_module_ids(self) -> List[str]:
        raise NotImplementedError()

    async def set_policies(
        self, bundle: PolicyBundle, transaction_id: Optional[str] = None
    ):
        raise NotImplementedError()

    async def get_policy_version(self) -> Optional[str]:
        raise NotImplementedError()

    async def set_policy_data(
        self,
        policy_data: JsonableValue,
        path: str = "",
        transaction_id: Optional[str] = None,
    ):
        raise NotImplementedError()

    async def delete_policy_data(
        self, path: str = "", transaction_id: Optional[str] = None
    ):
        raise NotImplementedError()

    async def get_data(self, path: str) -> Dict:
        raise NotImplementedError()

    async def get_instance_id(self) -> Optional[str]:
        """An id of the running policy store process, which a restart (with an
        empty store) replaces. Lets the data updater tell whether data it saved
        is still there without reading the data.

        Raises:
            NotImplementedError: the store has no such id.
            Exception: the id could not be read.
        """
        raise NotImplementedError()

    async def get_data_with_input(self, path: str, input: BaseModel) -> Dict:
        raise NotImplementedError()

    async def init_healthcheck_policy(self, policy_id: str, policy_code: str):
        raise NotImplementedError()

    async def log_transaction(self, transaction: StoreTransaction):
        raise NotImplementedError()

    async def is_healthy(self) -> bool:
        raise NotImplementedError()

    async def is_ready(self) -> bool:
        raise NotImplementedError()

    async def is_policy_ready(self) -> bool:
        """Whether a policy update has been saved, whatever the data's state.

        With OPAL_READY_WAITS_FOR_ALL_DATA_SOURCES on, /ready asks the
        store this and the data updater about the data. By default it is
        ``is_ready()``: a store that does not tell the two apart waits for
        its own data condition as well.
        """
        return await self.is_ready()

    async def start_liveness_probe(self) -> None:
        """Optionally start a background task that periodically probes the
        policy store for reachability.

        Concrete clients (e.g. OPA) override this to keep `is_healthy()`
        in sync with the policy store's live responsiveness. Default is
        a no-op so non-supporting stores remain unaffected.
        """
        return None

    async def stop_liveness_probe(self) -> None:
        """Cancel the background liveness probe started by
        `start_liveness_probe`, if any.

        Default is a no-op.
        """
        return None

    async def full_export(self, writer: AsyncTextIOWrapper) -> None:
        raise NotImplementedError()

    async def full_import(self, reader: AsyncTextIOWrapper) -> None:
        raise NotImplementedError()


class PolicyStoreTransactionContextManager(AbstractPolicyStore):
    def __init__(
        self,
        policy_store: "BasePolicyStoreClient",
        transaction_id=None,
        transaction_type=None,
        creation_time=None,
    ) -> None:
        self._store = policy_store
        # make sure we have  a transaction id
        self._transaction_id = transaction_id or uuid.uuid4().hex
        self._actions = []
        self._remotes_status: List[RemoteStatus] = []
        self._transaction_type = transaction_type
        self._creation_time = (
            datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
        )

    def __getattribute__(self, name: str) -> Any:
        # internal members are prefixed with '-'
        if name.startswith("_"):
            # return internal members as is
            return super().__getattribute__(name)
        else:
            # proxy to wrapped store
            store_attr = getattr(self._store, name)
            # methods that have a transaction id will get it automatically through this proxy
            if callable(store_attr) and (
                "transaction_id" in signature(store_attr).parameters
                or hasattr(store_attr, "affects_transaction")
            ):
                # record the call as an action in the transaction
                self._actions.append(name)
                return partial(store_attr, transaction_id=self._transaction_id)
            # return properties / and regular methods as is
            else:
                return store_attr

    def _update_remote_status(self, url: str, status: bool, error: str):
        self._remotes_status.append(
            {"remote_url": url, "succeed": status, "error": error}
        )

    async def __aenter__(self):
        await self._store.start_transaction(transaction_id=self._transaction_id)
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self._store.end_transcation(
            exc_type,
            exc,
            tb,
            transaction_id=self._transaction_id,
            actions=self._actions,
            transaction_type=self._transaction_type,
            remotes_status=self._remotes_status,
            creation_time=self._creation_time,
        )


class BasePolicyStoreClient(AbstractPolicyStore):
    """An interface for policy and policy-data store."""

    def transaction_context(
        self, transaction_id: str, transaction_type: str
    ) -> PolicyStoreTransactionContextManager:
        """
        Args:
            transaction_id : the id of the transaction

        Returns:
            PolicyStoreTranscationContextManager: a context manager for a transaction to be used in a async with statement
        """
        return PolicyStoreTransactionContextManager(
            self, transaction_id=transaction_id, transaction_type=transaction_type
        )

    async def start_transaction(self, transaction_id: str = None):
        """PolicyStoreTranscationContextManager calls here on __aenter__ Start
        a series of operations with the policy store."""
        pass

    async def end_transcation(
        self,
        exc_type=None,
        exc=None,
        tb=None,
        transaction_id: str = None,
        actions: List[str] = None,
        transaction_type: str = None,
        remotes_status: Optional[List[RemoteStatus]] = None,
        creation_time=None,
    ):
        """PolicyStoreTranscationContextManager calls here on __aexit__
        Complete a series of operations with the policy store.

        Args:
            exc_type: The exception type (if raised). Defaults to None.
            exc: The exception type (if raised). Defaults to None.
            tb: The traceback (if raised). Defaults to None.
            transaction_id (str, optional): The transaction id. Defaults to None.
            actions (List[str], optional): All the methods called in the transaction. Defaults to None.
        """
        exception_fetching_transaction = []
        if remotes_status:
            exception_fetching_transaction = [
                remote for remote in remotes_status if not remote["succeed"]
            ]
        elif transaction_id is None or not actions:
            return  # skip, nothing to do if we have no data to log

        end_time = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
        if exc is not None or exception_fetching_transaction:
            try:
                if exc is not None:
                    error_message = describe_error(exc)
                elif exception_fetching_transaction:
                    network_errors = [
                        remote.get("error", None)
                        for remote in exception_fetching_transaction
                    ]
                    network_errors = [
                        str(err) for err in network_errors if err is not None
                    ]
                    error_message = ";".join(network_errors) if network_errors else None
                else:
                    error_message = None
            except:  # maybe repr throws here
                error_message = None

            transaction = StoreTransaction(
                id=transaction_id,
                actions=actions,
                success=False,
                error=error_message or "",
                creation_time=creation_time,
                end_time=end_time,
                transaction_type=transaction_type,
                remotes_status=remotes_status,
            )

            logger.error(
                "OPA transaction failed, transaction id={id}, actions={actions}, error={err}",
                id=transaction_id,
                actions=repr(actions),
                err=error_message,
            )
        else:
            transaction = StoreTransaction(
                id=transaction_id,
                actions=actions,
                success=True,
                creation_time=creation_time,
                end_time=end_time,
                transaction_type=transaction_type,
                remotes_status=remotes_status,
            )

        await self.log_transaction(transaction)
