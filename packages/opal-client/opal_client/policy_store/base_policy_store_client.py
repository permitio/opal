import uuid
from datetime import UTC, datetime
from functools import partial
from inspect import signature
from types import TracebackType  # noqa: TC003  # inspect.signature() evaluates annotations
from typing import Any, Self, TypedDict, override

from aiofiles.threadpool.text import (
    AsyncTextIOWrapper,  # noqa: TC002  # store method annotations are evaluated at runtime
)
from fastapi import (
    Response,  # noqa: TC002  # store method annotations are evaluated at runtime
)
from opal_client.logger import logger
from opal_common.logging_utils.errors import describe_error
from opal_common.schemas.data import (
    JsonableValue,  # noqa: TC002  # store method annotations are evaluated at runtime
)
from opal_common.schemas.policy import (
    PolicyBundle,  # noqa: TC002  # store method annotations are evaluated at runtime
)
from opal_common.schemas.store import StoreTransaction
from pydantic import (
    BaseModel,  # noqa: TC002  # store method annotations are evaluated at runtime
)


class _RemoteStatusRecord(TypedDict):
    """A remote source's status in a transaction, as ``RemoteStatus`` fields."""

    remote_url: str | None
    succeed: bool
    error: str | None


class AbstractPolicyStore:
    """Holds only the interface of a policy store."""

    async def set_policy(
        self, policy_id: str, policy_code: str, transaction_id: str | None = None
    ) -> Response | None:
        """Write the policy module ``policy_id`` with the code ``policy_code``."""
        raise NotImplementedError

    async def get_policy(self, policy_id: str) -> str | None:
        """Return the code of the policy module ``policy_id``, or None."""
        raise NotImplementedError

    async def delete_policy(
        self, policy_id: str, transaction_id: str | None = None
    ) -> Response | None:
        """Delete the policy module ``policy_id``."""
        raise NotImplementedError

    async def get_policy_module_ids(self) -> list[str]:
        """Return the ids of the policy modules in the store."""
        raise NotImplementedError

    async def set_policies(self, bundle: PolicyBundle, transaction_id: str | None = None) -> None:
        """Write a policy bundle (complete or delta) to the store."""
        raise NotImplementedError

    async def get_policy_version(self) -> str | None:
        """Return the hash of the last policy bundle written, or None."""
        raise NotImplementedError

    async def set_policy_data(
        self,
        policy_data: JsonableValue,
        path: str = "",
        transaction_id: str | None = None,
    ) -> Response | None:
        """Write ``policy_data`` at ``path`` of the store's data."""
        raise NotImplementedError

    async def delete_policy_data(
        self, path: str = "", transaction_id: str | None = None
    ) -> Response | None:
        """Delete the data at ``path``, or all the data when ``path`` is empty."""
        raise NotImplementedError

    async def get_data(self, path: str) -> object:
        """Return the data at ``path`` (parsed JSON)."""
        raise NotImplementedError

    async def get_instance_id(self) -> str:
        """An id of the store's process, which a restart changes, as OPA's ``labels.id``.

        A store that restarts empty loses the data it was given, so a caller that compares the
        id with the one it read before can tell when to write that data again: the client's
        watch of an OPA it does not run (OPAL_POLICY_STORE_REHYDRATION_ENABLED), and the data
        updater before it trusts a "not modified" answer to a conditional fetch.

        Raises:
            NotImplementedError: the store has no such id.
        """
        raise NotImplementedError

    async def get_data_with_input(
        self,
        path: str,
        input: BaseModel,  # noqa: A002  # public parameter name
    ) -> Response | dict[str, Any]:
        """Evaluate the document at ``path`` against ``input``."""
        raise NotImplementedError

    async def init_healthcheck_policy(self, policy_id: str, policy_code: str) -> Response | None:
        """Write the health check policy, kept up to date with the transaction log."""
        raise NotImplementedError

    async def log_transaction(self, transaction: StoreTransaction) -> Response | None:
        """Record a finished transaction."""
        raise NotImplementedError

    async def is_healthy(self) -> bool:
        """Whether the store and its last updates are healthy."""
        raise NotImplementedError

    async def is_ready(self) -> bool:
        """Whether the store holds a policy and the data it waits for."""
        raise NotImplementedError

    async def is_policy_ready(self) -> bool:
        """Whether a policy update has been saved, or none is waited for, whatever the data's state.

        With OPAL_READY_WAITS_FOR_ALL_DATA_SOURCES on, /ready asks the
        store this and the data updater about the data. By default it is
        ``is_ready()``: a store that does not tell the two apart waits for
        its own data condition as well.
        """
        return await self.is_ready()

    def forget_ready(self) -> bool:
        """Have is_ready() wait for a policy and data again, as the engine restarts empty.

        The client calls it for the inline engine it runs, and for an OPA it does not run when
        it notices that OPA restarted (OPAL_POLICY_STORE_REHYDRATION_ENABLED). Default is a no-op.

        Returns:
            Whether the store was ready until now.
        """
        return False

    def awaits_policy(self) -> bool:
        """Whether the data files of the first policy since the engine started are still to come.

        They may bring the data that a patch changes a part of. So the data updater keeps a patch of
        data that the store lacks until ``wait_for_policy()`` returns, and then tries it once more:
        it passes ``data_may_come=False`` to ``patch_policy_data``, for the store to make one
        attempt. Default is False: such a patch is given up.

        A store whose ``patch_policy_data`` has that parameter also gets it for a patch that comes
        while an older update of the same data is being fetched. The updater tries the patch once
        more after that one.
        """
        return False

    async def wait_for_policy(self) -> None:
        """Wait until the store has the data files that it ``awaits_policy()`` for.

        Default is not to wait.
        """
        return

    async def start_liveness_probe(self) -> None:
        """Optionally start a background task that probes the policy store.

        The task periodically probes the policy store for reachability.
        Concrete clients (e.g. OPA) override this to keep `is_healthy()`
        in sync with the policy store's live responsiveness. Default is
        a no-op so non-supporting stores remain unaffected.
        """
        return

    async def stop_liveness_probe(self) -> None:
        """Cancel the background liveness probe started by `start_liveness_probe`, if any.

        Default is a no-op.
        """
        return

    async def full_export(self, writer: AsyncTextIOWrapper) -> None:
        """Write the store's policies and data to ``writer`` as JSON."""
        raise NotImplementedError

    async def full_import(self, reader: AsyncTextIOWrapper) -> None:
        """Load the policies and data that ``full_export`` wrote from ``reader``."""
        raise NotImplementedError


class PolicyStoreTransactionContextManager(AbstractPolicyStore):
    """A transaction with a policy store, used as an ``async with`` context.

    Proxies the store's methods; those that take a transaction id get this
    transaction's.
    """

    def __init__(
        self,
        policy_store: BasePolicyStoreClient,
        transaction_id: str | None = None,
        transaction_type: str | None = None,
    ) -> None:
        self._store = policy_store
        # make sure we have  a transaction id
        self._transaction_id = transaction_id or uuid.uuid4().hex
        self._actions: list[str] = []
        self._remotes_status: list[_RemoteStatusRecord] = []
        self._transaction_type = transaction_type
        self._creation_time = datetime.now(UTC).replace(tzinfo=None).isoformat()

    @override
    def __getattribute__(self, name: str) -> Any:
        # internal members are prefixed with '-'
        if name.startswith("_"):
            # return internal members as is
            return super().__getattribute__(name)
        # proxy to wrapped store
        store_attr = getattr(self._store, name)
        # methods that have a transaction id will get it automatically through this proxy
        if callable(store_attr) and (
            # the mark comes first: a burst makes thousands of writes, and signature() is slow
            hasattr(store_attr, "affects_transaction")
            or "transaction_id" in signature(store_attr).parameters
        ):
            # record the call as an action in the transaction
            self._actions.append(name)
            return partial(store_attr, transaction_id=self._transaction_id)
        # return properties / and regular methods as is
        return store_attr

    def _update_remote_status(self, url: str, *, status: bool, error: str | None) -> None:
        self._remotes_status.append({"remote_url": url, "succeed": status, "error": error})

    def _forget_actions(self) -> None:
        """Notes that the store took nothing of what was called so far: it is all called again."""
        self._actions.clear()

    async def __aenter__(self) -> Self:
        await self._store.start_transaction(transaction_id=self._transaction_id)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self._store.end_transaction(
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
        self, transaction_id: str | None, transaction_type: str
    ) -> PolicyStoreTransactionContextManager:
        """Start a transaction with the store.

        Args:
            transaction_id: the id of the transaction (a new one when None).
            transaction_type: the type of the transaction (policy or data).

        Returns:
            PolicyStoreTransactionContextManager: a context manager for a transaction to be
            used in a async with statement
        """
        return PolicyStoreTransactionContextManager(
            self, transaction_id=transaction_id, transaction_type=transaction_type
        )

    async def start_transaction(self, transaction_id: str | None = None) -> None:
        """Start a series of operations with the policy store.

        PolicyStoreTransactionContextManager calls here on __aenter__.
        """

    async def end_transaction(
        self,
        _exc_type: type[BaseException] | None = None,
        exc: BaseException | None = None,
        _tb: TracebackType | None = None,
        *,
        transaction_id: str | None = None,
        actions: list[str] | None = None,
        transaction_type: str | None = None,
        remotes_status: list[_RemoteStatusRecord] | None = None,
        creation_time: str | None = None,
    ) -> None:
        """Complete a series of operations with the policy store.

        PolicyStoreTransactionContextManager calls here on __aexit__.

        Args:
            _exc_type: The exception type (if raised). Defaults to None.
            exc: The exception type (if raised). Defaults to None.
            _tb: The traceback (if raised). Defaults to None.
            transaction_id (str, optional): The transaction id. Defaults to None.
            actions (List[str], optional): All the methods called in the transaction.
                Defaults to None.
            transaction_type: The type of the transaction (policy or data).
            remotes_status: The status of each remote source the transaction read.
            creation_time: When the transaction started (ISO 8601).

        Raises:
            ValueError: ``remotes_status`` is given without ``transaction_id`` or
                ``actions``.
        """
        exception_fetching_transaction: list[_RemoteStatusRecord] = []
        if remotes_status is not None and remotes_status:
            exception_fetching_transaction = [
                remote for remote in remotes_status if not remote["succeed"]
            ]
        elif transaction_id is None or actions is None or not actions:
            return  # skip, nothing to do if we have no data to log
        if transaction_id is None or actions is None:
            msg = "A transaction with remote statuses is logged with its id and actions"
            raise ValueError(msg)

        end_time = datetime.now(UTC).replace(tzinfo=None).isoformat()
        if exc is not None or exception_fetching_transaction:
            try:
                if exc is not None:
                    error_message = describe_error(exc)
                elif exception_fetching_transaction:
                    network_errors = [
                        remote.get("error", None) for remote in exception_fetching_transaction
                    ]
                    network_errors = [str(err) for err in network_errors if err is not None]
                    error_message = ";".join(network_errors) if network_errors else None
                else:
                    error_message = None
            except BaseException:  # noqa: BLE001  # maybe repr throws here (a bare except before)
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
