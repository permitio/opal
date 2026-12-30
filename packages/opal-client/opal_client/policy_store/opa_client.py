import asyncio
import contextlib
import functools
import io
import json
import ssl
import time
from collections.abc import Awaitable, Callable, Generator, Iterable, Iterator, Sequence
from contextlib import AbstractAsyncContextManager
from copy import deepcopy
from typing import (
    TYPE_CHECKING,
    Any,
    TypedDict,
    cast,
    override,
)
from urllib.parse import quote, urlencode

import aiohttp
import jsonpatch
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
from opal_client.policy_store.data_files import (
    ABSENT,
    DataChange,
    DataFilesUpdate,
    DataPath,
    StoredDataFiles,
    data_url_path,
    parse_action_path,
    parse_data_path,
    read_data_files,
    wrap_root_list,
)
from opal_client.policy_store.liveness_probe import LivenessProbeMixin
from opal_client.policy_store.schemas import PolicyStoreAuth
from opal_client.update_retry import is_patch_before_its_data, store_may_recover
from opal_client.utils import policy_store_json, proxy_response
from opal_common.engine.parsing import get_rego_package
from opal_common.git_utils.bundle_utils import BundleUtils
from opal_common.http_utils import (
    ProxyOptions,
    UnexpectedStatusError,
    env_proxy_options,
    redact_sensitive_text,
)
from opal_common.logging_utils.errors import describe_error
from opal_common.paths import PathUtils
from opal_common.schemas.policy import (
    PolicyBundle,  # noqa: TC002  # store method annotations are evaluated at runtime
)
from opal_common.schemas.store import StoreTransaction, TransactionType
from opal_common.synchronization.hierarchical_lock import HierarchicalLock
from pydantic import (
    BaseModel,  # noqa: TC002  # store method annotations are evaluated at runtime
)
from tenacity import retry, retry_all, retry_base, retry_if_exception

if TYPE_CHECKING:
    from opal_client.utils import SslContextKwargs
    from tenacity import RetryCallState
    from tenacity.stop import stop_base
    from tenacity.wait import wait_base


class _RetryConfig(TypedDict):
    """The tenacity arguments of a call to the policy store."""

    wait: wait_base
    stop: stop_base
    retry: retry_base


class OAuthTokenError(Exception):
    """The OAuth server set in OPAL_POLICY_STORE_AUTH_OAUTH_SERVER answered with an error status.

    Raised from the ``UnexpectedStatusError`` of that answer, by which ``store_may_recover`` tells
    whether it may pass. It is no answer of OPA's, so nothing takes it for one.
    """


class _RefusedOAuthToken(retry_base):
    """Makes a call of an ``OpaClient`` again when OPA answered 401 to the OAuth token it sent.

    The next attempt takes a new token if the old one has expired meanwhile. A static token, a
    client certificate or no credentials at all would be refused again.
    """

    @override
    def __call__(self, retry_state: RetryCallState) -> bool:
        outcome = retry_state.outcome
        if outcome is None or not outcome.failed:
            return False
        error = outcome.exception()
        client: object = retry_state.args[0] if retry_state.args else None
        return (
            isinstance(error, UnexpectedStatusError)
            and error.status == status.HTTP_401_UNAUTHORIZED
            and isinstance(client, OpaClient)
            and client._auth_type == PolicyStoreAuth.OAUTH  # noqa: SLF001  # its own calls' retry
        )


#: The attempts of OPAL_POLICY_STORE_CONN_RETRY, for a call that did not reach OPA (or the OAuth
#: server) or that it could not serve then, and for OPA's 401 to an OAuth token. Any
#: aiohttp.ClientError or OSError counts as not reaching it, a URL that is not valid and a
#: certificate that does not verify too. A call that it refused (any other 4xx status but 408, 425
#: and 429), or that the client could not make (such as for data it cannot encode), would fail
#: again, so it is made once.
_CONN_RETRY = opal_client_config.POLICY_STORE_CONN_RETRY.toTenacityConfig()
RETRY_CONFIG: _RetryConfig = {
    "wait": _CONN_RETRY["wait"],
    "stop": _CONN_RETRY["stop"],
    "retry": retry_if_exception(store_may_recover) | _RefusedOAuthToken(),
}


def _data_may_come(patch: RetryCallState) -> bool:
    return patch.kwargs.get("data_may_come") is not False


#: For a patch of data: as RETRY_CONFIG, and OPA's 404 too. The data that a patch changes may
#: arrive a moment later, as the data files of the policy bundle do when the client starts, and OPA
#: takes nothing of a patch that it answers 404.
_PATCH_RETRY_CONFIG: _RetryConfig = {
    "wait": _CONN_RETRY["wait"],
    "stop": _CONN_RETRY["stop"],
    "retry": RETRY_CONFIG["retry"]
    | retry_all(retry_if_exception(is_patch_before_its_data), _data_may_come),
}


class _OAuthToken(TypedDict):
    """A cached OAuth access token and when to fetch a new one."""

    token: str | None
    expires: float
    #: Whether the OAuth server did not say how long the token is valid.
    is_lifetime_assumed: bool


def _policy_path(policy_id: str) -> str:
    """The policy module id as the end of a URL path, which OPA decodes back to the id.

    Every character but letters, digits, ``_.-~`` and ``/`` is percent-encoded. Unencoded, a ``?``
    or a ``#`` would start the query or the fragment and cut the id there, and a ``%`` with two
    hex digits after it (``a%20b.rego``) would reach OPA as the character they encode.
    """
    return quote(policy_id, safe="/")


def should_ignore_path(path: str, ignore_paths: list[str]) -> bool:
    """Helper function to check if the policy-store should ignore the given path."""
    paths_to_ignore = [p for p in ignore_paths if not p.startswith("!")]
    paths_to_not_ignore = [p[1:] for p in ignore_paths if p.startswith("!")]

    # Check if the path matches any path to not be ignored
    if PathUtils.glob_style_match_path_to_list(path, paths_to_not_ignore) is not None:
        return False

    # Check if the path matches any path to be ignored
    return PathUtils.glob_style_match_path_to_list(path, paths_to_ignore) is not None


def affects_transaction[F: Callable[..., object]](func: F) -> F:
    """Mark a method as write (affecting state of transaction) for transaction log."""
    vars(func)["affects_transaction"] = True
    return func


#: How much of a policy store's error reply that is not JSON goes into the
#: error raised for it.
_ERROR_REPLY_EXCERPT_LENGTH = 200

#: How many changes of the data files go into one request.
_CHANGES_PER_PATCH = 1000

#: About how many bytes of JSON the changes of the data files in one request have. A larger change
#: goes alone.
_BYTES_PER_PATCH = 2**20

#: Over this many bytes a request body is streamed: aiohttp writes a smaller one at once, which
#: would hold the event loop.
_STREAMED_BODY_BYTES = 2**20

#: How long OPA may take to list the keys of a folder, for which it evaluates the rules in it.
_KEYS_TIMEOUT_SECONDS = 30

#: How long an OAuth token is used when the server leaves out ``expires_in``, which is optional.
#: Short, so that the token is seldom sent after it expired, and long enough for the writes of an
#: update to share one. If it expires sooner, OPA's 401 makes the client ask for a new one.
_ASSUMED_TOKEN_LIFETIME_SECONDS = 60

#: How long the OAuth server has to answer. A write to OPA holds the lock of its path meanwhile.
_TOKEN_REQUEST_TIMEOUT_SECONDS = 30

#: How long OPA has to answer a read of its configuration, for its instance id.
_CONFIG_TIMEOUT_SECONDS = 10

#: The kinds of auth that send OPA a token in the Authorization header.
_TOKEN_AUTH_TYPES = frozenset({PolicyStoreAuth.TOKEN, PolicyStoreAuth.OAUTH})


def _request_body(text: str) -> bytes | io.BytesIO:
    """A request body as aiohttp takes it, streamed when it is large.

    A stream is read once, so each attempt needs its own.
    """
    encoded = text.encode()
    return io.BytesIO(encoded) if len(encoded) > _STREAMED_BODY_BYTES else encoded


def _patch_batches(changes: Iterable[DataChange]) -> Iterator[list[tuple[DataChange, str]]]:
    """The changes with their JSON-patch actions, in batches for one request each.

    A batch is closed at ``_CHANGES_PER_PATCH`` changes, or before its actions would pass
    ``_BYTES_PER_PATCH``.
    """
    batch: list[tuple[DataChange, str]] = []
    size = 0
    for change in changes:
        action = json.dumps(change.as_patch_action())
        if batch and (len(batch) == _CHANGES_PER_PATCH or size + len(action) > _BYTES_PER_PATCH):
            yield batch
            batch = []
            size = 0
        batch.append((change, action))
        size += len(action) + 1
    if batch:
        yield batch


def _error_reply_detail(body: str) -> object:
    """A policy store's error reply as the error raised for it shows it.

    The reply parsed, when it is JSON. Otherwise (a proxy's error page,
    cedar-agent's HTML 422) the start of its text on one line, with any
    credential in it masked: a proxy's error page may echo the request's
    Authorization header.
    """
    try:
        return json.loads(body)
    except ValueError:
        pass
    text = redact_sensitive_text(" ".join(body.split()))
    if len(text) > _ERROR_REPLY_EXCERPT_LENGTH:
        return f"{text[:_ERROR_REPLY_EXCERPT_LENGTH]}..."
    return text


def _refused_for_package(response: Response) -> bool:
    """Whether OPA refused the request since it protects the module's package.

    From 1.23.3 on, it protects ``system`` and all below it from its Policy API.
    """
    return (
        response.status_code == status.HTTP_400_BAD_REQUEST
        and b"access to protected packages" in bytes(response.body)
    )


def _how_to_allow(package: str | None) -> str:
    return (
        f'add "{package}" to server.apis.policy.allowed_packages in the OPA configuration file '
        "and restart OPA"
    )


async def _refuse_other_statuses(
    raw_response: aiohttp.ClientResponse, accepted_status_codes: list[int]
) -> None:
    """Accept the policy store's reply for its status.

    Raises:
        UnexpectedStatusError: the reply's status is not one of
            ``accepted_status_codes``. The message names the status and the
            reply: parsed when it is JSON, else the start of its text, whatever
            its content type and charset.
    """
    if raw_response.status not in accepted_status_codes:
        error = _error_reply_detail(await raw_response.text(errors="replace"))
        msg = f"Policy store: unexpected status code: {raw_response.status}, error: {error}"
        raise UnexpectedStatusError(msg, raw_response.status)


async def proxy_response_unless_invalid(
    raw_response: aiohttp.ClientResponse, accepted_status_codes: list[int]
) -> Response:
    """The policy store's reply, proxied.

    Raises:
        UnexpectedStatusError: the reply's status is not one of
            ``accepted_status_codes``.
    """
    await _refuse_other_statuses(raw_response, accepted_status_codes)
    return await proxy_response(raw_response)


async def _read_token_reply(reply: aiohttp.ClientResponse) -> _OAuthToken:
    """The token in the OAuth server's reply.

    Raises:
        OAuthTokenError: the status is an error.
        aiohttp.ClientPayloadError: the reply has no token in it, which may pass.

    The messages leave the reply out, since it may hold a token or the client's credentials.
    """
    msg = (
        "The OAuth server set in OPAL_POLICY_STORE_AUTH_OAUTH_SERVER gave no access token: "
        f"it answered with status {reply.status}"
    )
    if not reply.ok:
        logger.warning(msg)
        raise OAuthTokenError(msg) from UnexpectedStatusError(msg, reply.status)

    try:
        content = json.loads(await reply.read())
    except ValueError:
        content = None
    token = content.get("access_token") if isinstance(content, dict) else None
    if not isinstance(content, dict) or not isinstance(token, str) or not token:
        msg = f"{msg}, without an access_token in a JSON object"
        raise aiohttp.ClientPayloadError(msg)

    try:
        # some servers send the number as a string
        lifetime = float(content["expires_in"])
    except KeyError, TypeError, ValueError:
        logger.info(
            "got access_token with no lifetime, using it for {} seconds",
            _ASSUMED_TOKEN_LIFETIME_SECONDS,
        )
        return {
            "token": token,
            "expires": time.time() + _ASSUMED_TOKEN_LIFETIME_SECONDS,
            "is_lifetime_assumed": True,
        }
    logger.info("got access_token, expires in {:.0f} seconds", lifetime)
    return {
        "token": token,
        # refresh token before it expires, lets subtract 10 seconds
        "expires": time.time() + lifetime - 10,
        "is_lifetime_assumed": False,
    }


class OpaTransactionLogState:
    """Holds a mutable state of the transaction log.

    can persist to OPA as hardcoded policy
    """

    def __init__(
        self,
        *,
        data_updater_enabled: bool = True,
        policy_updater_enabled: bool = True,
    ) -> None:
        self._data_updater_disabled = not data_updater_enabled
        self._policy_updater_disabled = not policy_updater_enabled
        self._num_successful_policy_transactions = 0
        self._num_failed_policy_transactions = 0
        self._num_successful_data_transactions = 0
        self._num_failed_data_transactions = 0
        # whether a transaction of each kind succeeded, or the backup was loaded, since the engine
        # last started
        self._engine_has_policy = False
        self._engine_has_data = False
        # whether the engine got the data files of a full bundle, or the backup, since it last
        # started. It can have them without the policy, of which OPA may refuse a module
        self._engine_has_data_files = False
        # whether a backup is still to be loaded into the engine
        self._awaits_backup = False
        # set once the engine has them. One for each wait, as an event belongs to the event loop
        # it is awaited in, and the client may be started again in another one
        self._data_file_waits: set[asyncio.Event] = set()
        self._last_policy_transaction: StoreTransaction | None = None
        self._last_failed_policy_transaction: StoreTransaction | None = None
        self._last_data_transaction: StoreTransaction | None = None
        self._last_failed_data_transaction: StoreTransaction | None = None
        # whether the latest transaction of each kind failed
        self._latest_policy_transaction_failed = False
        self._latest_data_transaction_failed = False
        # Live reachability of the underlying policy engine, maintained by an
        # external background sampler (see OpaClient liveness probe). Default
        # is True so that, before the first probe completes, /healthy reflects
        # only the transaction state — preserving the historical behavior
        # immediately after startup. The probe will flip this to False if OPA
        # becomes unreachable.
        self._engine_reachable: bool = True

    @property
    def policy_ready(self) -> bool:
        """Whether the engine got a policy since it started, or none is to come.

        It gets one by a transaction or a backup. With policy updates off, only a backup that is
        still to be loaded brings one.
        """
        if self._engine_has_policy:
            return True
        return self._policy_updater_disabled and not self._awaits_backup

    @property
    def has_data_files(self) -> bool:
        """Whether the engine got a policy's data files, or the backup, since it started.

        Also when it refused one of the files, as it would again.
        """
        return self._engine_has_data_files

    async def wait_for_data_files(self) -> None:
        """Waits until the engine ``has_data_files``."""
        if self._engine_has_data_files:
            return
        has_data_files = asyncio.Event()
        self._data_file_waits.add(has_data_files)
        try:
            await has_data_files.wait()
        finally:
            self._data_file_waits.remove(has_data_files)

    def note_data_files(self) -> None:
        """Notes that the engine has the data files of a full bundle, or refused one of them."""
        self._engine_has_data_files = True
        for has_data_files in self._data_file_waits:
            has_data_files.set()

    @property
    def ready(self) -> bool:
        """Whether the engine got a policy and data, each unless its updates are off."""
        is_ready: bool = self.policy_ready and (
            self._data_updater_disabled or self._engine_has_data
        )
        return is_ready

    def forget_ready(self) -> None:
        """Notes that the engine starts again, without policy and data."""
        self._engine_has_policy = False
        self._engine_has_data = False
        self._engine_has_data_files = False

    def expect_backup(self, *, expected: bool) -> None:
        """Notes whether a backup is still to be loaded into the engine."""
        self._awaits_backup = expected

    def note_loaded_backup(self) -> None:
        """Notes that the engine has the policy and data of the backup."""
        self._awaits_backup = False
        self._engine_has_policy = True
        self._engine_has_data = True
        self.note_data_files()

    @property
    def engine_reachable(self) -> bool:
        """Whether the liveness probe last reached the policy engine."""
        return self._engine_reachable

    def set_engine_reachable(self, value: bool) -> None:  # noqa: FBT001  # public, called positionally
        """Record whether the liveness probe reached the policy engine."""
        self._engine_reachable = value

    @property
    def healthy(self) -> bool:
        """Whether the last transactions succeeded and the engine is reachable."""
        policy_updater_is_healthy: bool = (
            self._last_policy_transaction is not None and self._last_policy_transaction.success
        )
        data_updater_is_healthy: bool = (
            self._last_data_transaction is not None and self._last_data_transaction.success
        )
        if opal_client_config.HEALTH_REFLECTS_LAST_UPDATE:
            policy_updater_is_healthy = (
                policy_updater_is_healthy and not self._latest_policy_transaction_failed
            )
            data_updater_is_healthy = (
                data_updater_is_healthy and not self._latest_data_transaction_failed
            )
        transactions_healthy: bool = (
            self._policy_updater_disabled or policy_updater_is_healthy
        ) and (self._data_updater_disabled or data_updater_is_healthy)
        is_healthy: bool = transactions_healthy and self._engine_reachable

        # Logged at DEBUG in both branches: with the background liveness
        # probe in place, /healthy can be polled at high frequency while
        # the engine is down. The probe loop already logs INFO on
        # transitions, so we don't need a per-evaluation WARNING here.
        logger.debug(
            "OPA client health: {} (policy: {}, data: {}, engine_reachable: {})",
            is_healthy,
            policy_updater_is_healthy,
            data_updater_is_healthy,
            self._engine_reachable,
        )

        return is_healthy

    @property
    def last_policy_transaction(self) -> dict[str, Any]:
        """The last successful policy transaction, as a dict ({} if none)."""
        if self._last_policy_transaction is None:
            return {}
        return self._last_policy_transaction.model_dump()

    @property
    def last_data_transaction(self) -> dict[str, Any]:
        """The last successful data transaction, as a dict ({} if none)."""
        if self._last_data_transaction is None:
            return {}
        return self._last_data_transaction.model_dump()

    @property
    def last_failed_policy_transaction(self) -> dict[str, Any]:
        """The last failed policy transaction, as a dict ({} if none)."""
        if self._last_failed_policy_transaction is None:
            return {}
        return self._last_failed_policy_transaction.model_dump()

    @property
    def last_failed_data_transaction(self) -> dict[str, Any]:
        """The last failed data transaction, as a dict ({} if none)."""
        if self._last_failed_data_transaction is None:
            return {}
        return self._last_failed_data_transaction.model_dump()

    @property
    def transaction_policy_statistics(self) -> dict[str, int]:
        """How many policy transactions succeeded and failed."""
        return {
            "successful": self._num_successful_policy_transactions,
            "failed": self._num_failed_policy_transactions,
        }

    @property
    def transaction_data_statistics(self) -> dict[str, int]:
        """How many data transactions succeeded and failed."""
        return {
            "successful": self._num_successful_data_transactions,
            "failed": self._num_failed_data_transactions,
        }

    def _is_policy_transaction(self, transaction: StoreTransaction) -> bool:
        return transaction.transaction_type == TransactionType.policy

    def _is_data_transaction(self, transaction: StoreTransaction) -> bool:
        return transaction.transaction_type == TransactionType.data

    def process_transaction(self, transaction: StoreTransaction) -> None:
        """Mutates the state into a new state that can be then persisted as hardcoded policy."""
        logger.debug(
            "processing store transaction: {transaction}",
            transaction=transaction.model_dump(),
        )
        if self._is_policy_transaction(transaction):
            self._latest_policy_transaction_failed = not transaction.success
            if transaction.success:
                self._last_policy_transaction = transaction
                self._num_successful_policy_transactions += 1
                self._engine_has_policy = True
            else:
                self._last_failed_policy_transaction = transaction
                self._num_failed_policy_transactions += 1

        elif self._is_data_transaction(transaction):
            self._latest_data_transaction_failed = not transaction.success
            if transaction.success:
                self._last_data_transaction = transaction
                self._num_successful_data_transactions += 1
                self._engine_has_data = True
            else:
                self._last_failed_data_transaction = transaction
                self._num_failed_data_transactions += 1


class OpaTransactionLogPolicyWriter:
    """Writes the transaction log state to OPA as the health check policy."""

    def __init__(
        self,
        policy_store: OpaClient,
        policy_id: str,
        policy_template: str,
    ) -> None:
        self._store = policy_store
        self._policy_id = policy_id
        self._policy_template = policy_template
        self._is_refused = False

    @staticmethod
    def _format_with_json(template: str, **kwargs: object) -> str:
        encoded = {k: json.dumps(v) for k, v in kwargs.items()}
        return template.format(**encoded)

    async def persist(self, state: OpaTransactionLogState) -> Response | None:
        """Renders the policy template with the current state, and tries once to write it to OPA."""
        logger.info(
            "persisting health check policy: ready={ready}, healthy={healthy}",
            ready=state.ready,
            healthy=state.healthy,
        )
        policy_statistics = state.transaction_policy_statistics
        data_statistics = state.transaction_data_statistics
        logger.info(
            "Policy and data statistics: policy: (successful {success_policy}, failed "
            "{failed_policy});\tdata: (successful {success_data}, failed {failed_data})",
            success_policy=policy_statistics["successful"],
            failed_policy=policy_statistics["failed"],
            success_data=data_statistics["successful"],
            failed_data=data_statistics["failed"],
        )
        policy_code = self._format_with_json(
            self._policy_template,
            ready=state.ready,
            healthy=state.healthy,
            last_policy_transaction=state.last_policy_transaction,
            last_failed_policy_transaction=state.last_failed_policy_transaction,
            last_data_transaction=state.last_data_transaction,
            last_failed_data_transaction=state.last_failed_data_transaction,
            transaction_data_statistics=state.transaction_data_statistics,
            transaction_policy_statistics=state.transaction_policy_statistics,
        )
        # set_policy would repeat the write with a state that can be out of date by then
        response = await self._store._put_policy(self._policy_id, policy_code)  # noqa: SLF001
        if response is None or response.status_code == status.HTTP_200_OK:
            self._is_refused = False
        elif not self._is_refused:
            # once, and not again at each transaction
            self._is_refused = True
            advice = (
                f". To let OPA take it, {_how_to_allow(get_rego_package(policy_code))}"
                if _refused_for_package(response)
                else ""
            )
            logger.error(
                "OPA refused the health check policy, so data.system.opal is missing or out of "
                "date: {answer}{advice}",
                answer=_error_reply_detail(bytes(response.body).decode()),
                advice=advice,
            )
        return response


def _list_index(document: list[Any], segment: str, *, allow_append: bool) -> int:
    """The index a path segment names in a list, as OPA reads it for a write."""
    upper_bound = len(document) if allow_append else len(document) - 1
    digits = segment.lstrip("0") or "0"
    is_index = segment.isascii() and segment.isdigit()
    index = int(digits) if is_index and len(digits) <= len(str(upper_bound)) else -1
    if not 0 <= index <= upper_bound:
        msg = f"'{segment}' is not an index of a list of {len(document)}"
        raise ValueError(msg)
    return index


def _set_in_document(document: dict[str, Any], segments: list[str], value: object) -> None:
    """Writes ``value`` at ``segments`` the way OPA's PUT /v1/data does.

    A missing parent becomes an object; a numeric segment indexes only
    an existing list, within its length, and the value goes before the
    item that is there. No list is created or grown to reach an index.
    """
    parent: Any = document
    for segment in segments[:-1]:
        if isinstance(parent, dict):
            parent = parent.setdefault(segment, {})
            continue
        if isinstance(parent, list):
            parent = parent[_list_index(parent, segment, allow_append=False)]
            continue
        msg = f"'{segment}' is under a value that is not a document"
        raise ValueError(msg)
    last = segments[-1]
    if isinstance(parent, dict):
        parent[last] = value
        return
    if isinstance(parent, list):
        parent.insert(_list_index(parent, last, allow_append=True), value)
        return
    msg = f"'{last}' is under a value that is not a document"
    raise ValueError(msg)


def _json_pointer(path: DataPath) -> str:
    return "".join(f"/{key.replace('~', '~0').replace('/', '~1')}" for key in path)


class OpaStaticDataCache:
    """Caching OPA's static data, so we can back it up without querying.

    /v1/data which also includes virtual documents.
    """

    def __init__(self) -> None:
        self._root_data: dict[str, Any] = {}
        #: Whether the client wrote to OPA yet, be it to delete all data.
        self.is_written = False

    def set(self, path: str, data: object) -> None:
        """Write ``data`` at ``path`` of the copy, as OPA's PUT /v1/data does."""
        self.is_written = True
        segments = list(parse_data_path(path))
        if not segments:
            assert isinstance(data, dict), ValueError("Setting root document must be a dict")  # noqa: S101  # existing guard, kept
            self._root_data = data.copy()
            return
        try:
            _set_in_document(self._root_data, segments, data)
        except ValueError as e:
            logger.warning(
                "Offline backup copy left unchanged at {path}: {reason}",
                path=path,
                reason=str(e),
            )

    def patch(self, path: str, actions: list[dict[str, Any]]) -> None:
        """Apply the JSON-patch ``actions``, as OPA was sent them, at ``path`` of the copy."""
        self.is_written = True
        patch = jsonpatch.JsonPatch(
            [
                {**action, "path": _json_pointer(parse_action_path(path, action.get("path", "")))}
                for action in actions
            ]
        )
        try:
            # an action on the root makes a new document, also in place
            self._root_data = patch.apply(self._root_data, in_place=True)
        except (jsonpatch.JsonPatchException, jsonpatch.JsonPointerException) as e:
            # OPA took the patch, so the copy differs from OPA's data already
            logger.warning(
                "Offline backup copy not fully patched at {path}: {reason}",
                path=path or "/",
                reason=str(e),
            )

    def delete(self, path: str) -> None:
        """Delete ``path`` from the copy, or all of it for the root."""
        self.is_written = True
        keys = parse_data_path(path)
        if not keys:
            self._root_data = {}
            return
        patch = jsonpatch.JsonPatch([{"op": "remove", "path": _json_pointer(keys)}])
        # a bundle that is stored again deletes again what it deleted before it failed, and a path
        # under a string is a TypeError
        with contextlib.suppress(
            jsonpatch.JsonPatchException, jsonpatch.JsonPointerException, TypeError
        ):
            patch.apply(self._root_data, in_place=True)

    def get_data(self) -> dict[str, Any]:
        """Return the copy of OPA's static data."""
        return self._root_data


def _refuse_unset_settings(auth_name: str, settings: dict[str, str | None]) -> None:
    """Log each of ``settings`` that is None, then raise if any is.

    Args:
        auth_name: The auth type the settings are for, as the error names it.
        settings: The settings the auth type needs, by name.

    Raises:
        Exception: Some setting is None.
    """
    unset = False
    for name, value in settings.items():
        if value is None:
            unset = True
            logger.error("{} can not be empty", name)
    if unset:
        msg = f"required variables for {auth_name} are not set"
        raise Exception(msg)  # noqa: TRY002  # the exception type stays as it was


class OpaClient(LivenessProbeMixin, BasePolicyStoreClient):
    """Communicates with OPA via its REST API."""

    def __init__(
        self,
        opa_server_url: str | None = None,
        *,
        opa_auth_token: str | None = None,
        auth_type: PolicyStoreAuth = PolicyStoreAuth.NONE,
        oauth_client_id: str | None = None,
        oauth_client_secret: str | None = None,
        oauth_server: str | None = None,
        data_updater_enabled: bool = True,
        policy_updater_enabled: bool = True,
        cache_policy_data: bool = False,
        tls_client_cert: str | None = None,
        tls_client_key: str | None = None,
        tls_ca: str | None = None,
    ) -> None:
        base_url = opa_server_url or opal_client_config.POLICY_STORE_URL
        self._opa_url = f"{base_url}/v1"
        self._policy_version: str | None = None
        self._lock = asyncio.Lock()
        self._data_files = StoredDataFiles()
        # Held by path while data is written, so that a bundle's changes to the data files are
        # worked out and written with no data update in between
        self._data_lock = HierarchicalLock()
        self._policy_updater_enabled = policy_updater_enabled
        self._token = opa_auth_token
        self._auth_type: PolicyStoreAuth = auth_type
        self._oauth_client_id = oauth_client_id
        self._oauth_client_secret = oauth_client_secret
        self._oauth_server = oauth_server
        self._oauth_token_cache: _OAuthToken = {
            "token": None,
            "expires": 0,
            "is_lifetime_assumed": False,
        }
        # the request for a new token that each request to OPA in need of one waits for
        self._oauth_token_request: asyncio.Task[str | None] | None = None
        self._tls_client_cert = tls_client_cert
        self._tls_client_key = tls_client_key
        self._tls_ca = tls_ca

        self._verify_auth_settings()

        logger.info("Authentication mode for policy store: {}", auth_type)

        # custom SSL context
        self._custom_ssl_context = self._get_custom_ssl_context()
        self._ssl_context_kwargs: SslContextKwargs = (
            {"ssl": self._custom_ssl_context} if self._custom_ssl_context is not None else {}
        )

        self._transaction_state = OpaTransactionLogState(
            data_updater_enabled=data_updater_enabled,
            policy_updater_enabled=policy_updater_enabled,
        )
        # as long as this is null, persisting transaction log to OPA is disabled
        self._transaction_state_writer: OpaTransactionLogPolicyWriter | None = None
        # one write at a time, so that an older state does not replace a newer one
        self._transaction_state_lock = asyncio.Lock()
        self._engine_restarts = 0

        self._policy_data_cache: OpaStaticDataCache | None = None
        if cache_policy_data:
            self._policy_data_cache = OpaStaticDataCache()

        self._init_liveness_probe()

    def _verify_auth_settings(self) -> None:
        if self._auth_type == PolicyStoreAuth.TOKEN:
            _refuse_unset_settings("token auth", {"POLICY_STORE_AUTH_TOKEN": self._token})

        if self._auth_type == PolicyStoreAuth.OAUTH:
            _refuse_unset_settings(
                "oauth",
                {
                    "POLICY_STORE_AUTH_OAUTH_CLIENT_ID": self._oauth_client_id,
                    "POLICY_STORE_AUTH_OAUTH_CLIENT_SECRET": self._oauth_client_secret,
                    "POLICY_STORE_AUTH_OAUTH_SERVER": self._oauth_server,
                },
            )

        if self._auth_type == PolicyStoreAuth.TLS:
            _refuse_unset_settings(
                "tls",
                {
                    "POLICY_STORE_TLS_CLIENT_CERT": self._tls_client_cert,
                    "POLICY_STORE_TLS_CLIENT_KEY": self._tls_client_key,
                    "POLICY_STORE_TLS_CA": self._tls_ca,
                },
            )

    def _get_custom_ssl_context(self) -> ssl.SSLContext | None:
        if self._tls_ca is None or not self._tls_ca:
            return None

        ssl_context = ssl.create_default_context(
            purpose=ssl.Purpose.SERVER_AUTH, cafile=self._tls_ca
        )

        client_key, client_cert = self._tls_client_key, self._tls_client_cert
        if client_key is not None and client_key and client_cert is not None and client_cert:
            ssl_context.load_cert_chain(certfile=client_cert, keyfile=client_key)

        return ssl_context

    @override
    async def get_policy_version(self) -> str | None:
        return self._policy_version

    @retry(**RETRY_CONFIG)
    async def _get_oauth_token(self) -> _OAuthToken:
        """Asks the OAuth server for a token, with the client ID and secret as Basic credentials.

        The session has no ``trust_env``: aiohttp would then also read ``~/.netrc`` for the OAuth
        server's host, and refuse the request when it has credentials there beside the
        Authorization header. The proxy is taken from the environment, as ``trust_env`` would.
        """
        logger.info("Retrieving a new OAuth access_token.")
        # __init__ refuses OAuth auth without these three settings
        oauth_server = cast("str", self._oauth_server)
        oauth_client_id = cast("str", self._oauth_client_id)
        oauth_client_secret = cast("str", self._oauth_client_secret)
        headers = {
            "accept": "application/json",
            "content-type": "application/x-www-form-urlencoded;charset=UTF-8",
            # latin1, as aiohttp's deprecated BasicAuth encoded them
            "authorization": aiohttp.encode_basic_auth(
                oauth_client_id, oauth_client_secret, encoding="latin1"
            ),
        }
        proxy_options = await env_proxy_options(oauth_server, headers)

        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=_TOKEN_REQUEST_TIMEOUT_SECONDS),
        ) as session:
            try:
                async with session.post(
                    oauth_server,
                    data=urlencode({"grant_type": "client_credentials"}).encode("utf-8"),
                    **proxy_options,
                ) as oauth_response:
                    return await _read_token_reply(oauth_response)
            except (aiohttp.ClientError, TimeoutError) as e:
                logger.warning("OAuth server connection error: {err}", err=describe_error(e))
                raise

    async def _renew_oauth_token(self) -> str | None:
        self._oauth_token_cache = await self._get_oauth_token()
        return self._oauth_token_cache["token"]

    async def _get_auth_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self._auth_type == PolicyStoreAuth.TOKEN:
            if self._token is not None:
                headers.update({"Authorization": f"Bearer {self._token}"})

        elif self._auth_type == PolicyStoreAuth.OAUTH:
            token = self._oauth_token_cache["token"]
            if token is None or time.time() > self._oauth_token_cache["expires"]:
                if self._oauth_token_request is None or self._oauth_token_request.done():
                    self._oauth_token_request = asyncio.create_task(self._renew_oauth_token())
                token = await asyncio.shield(self._oauth_token_request)

            headers.update({"Authorization": f"Bearer {token}"})

        return headers

    def _opa_session(self) -> aiohttp.ClientSession:
        """A session for a request to OPA with the options of ``_request_options``.

        When they carry a token, the session has no ``trust_env``, which would also read
        ``~/.netrc`` for OPA's host and refuse the request when it has credentials there beside
        the Authorization header. Without a token, ``trust_env`` sends the netrc file's
        credentials for OPA's host, as before.
        """
        return aiohttp.ClientSession(
            trust_env=self._auth_type not in _TOKEN_AUTH_TYPES,
            middlewares=(self._renew_refused_token,),
        )

    async def _request_options(self, headers: dict[str, str]) -> ProxyOptions:
        """The headers and proxy options of a request to OPA with ``headers``.

        With a token, the session has no ``trust_env``: the proxy is taken from the environment,
        as ``trust_env`` would, with its credentials in a Proxy-Authorization header (see
        ``env_proxy_options``). Without, ``trust_env`` takes it.
        """
        if self._auth_type in _TOKEN_AUTH_TYPES:
            return await env_proxy_options(self._opa_url, headers)
        return {"headers": headers, "proxy": None, "proxy_headers": None}

    async def _renew_refused_token(
        self, request: aiohttp.ClientRequest, handler: aiohttp.ClientHandlerType
    ) -> aiohttp.ClientResponse:
        """Sends a request, and once more with a new token if OPA answers 401 to its OAuth token.

        Only for a token whose lifetime is not known, which may have expired. Any other that OPA
        refuses would be refused again.
        """
        response = await handler(request)
        # aiohttp leaves the token out of a request that was redirected to another host, which has
        # no such header then, or one with the credentials for that host
        refused = request.headers.get("Authorization", "")
        if (
            response.status != status.HTTP_401_UNAUTHORIZED
            or not refused.startswith("Bearer ")
            or not self._oauth_token_cache["is_lifetime_assumed"]
        ):
            return response
        response.release()
        # unless another request has got a new one since
        if refused == f"Bearer {self._oauth_token_cache['token']}":
            logger.info("OPA refused the access_token, whose lifetime is not known")
            self._oauth_token_cache["token"] = None
        request.headers.update(await self._get_auth_headers())
        return await handler(request)

    @override
    @affects_transaction
    @retry(**RETRY_CONFIG)
    async def set_policy(
        self,
        policy_id: str,
        policy_code: str,
        transaction_id: str | None = None,
    ) -> Response | None:
        return await self._put_policy(policy_id, policy_code)

    async def _put_policy(self, policy_id: str, policy_code: str) -> Response | None:
        """Write a policy module, with one try."""
        # ignore explicitly configured paths
        if should_ignore_path(policy_id, opal_client_config.POLICY_STORE_POLICY_PATHS_TO_IGNORE):
            logger.info(
                "Ignoring setting policy - {}, set in POLICY_STORE_POLICY_PATHS_TO_IGNORE.",
                policy_id,
            )
            return None
        async with self._opa_session() as session:
            try:
                headers = await self._get_auth_headers()
                options = await self._request_options({"content-type": "text/plain", **headers})

                async with session.put(
                    f"{self._opa_url}/policies/{_policy_path(policy_id)}",
                    data=_request_body(policy_code),
                    **options,
                    **self._ssl_context_kwargs,
                ) as opa_response:
                    return await proxy_response_unless_invalid(
                        opa_response,
                        accepted_status_codes=[
                            status.HTTP_200_OK,
                            # No point in immediate retry, this means erroneous rego (bad syntax,
                            # duplicated definition, etc)
                            status.HTTP_400_BAD_REQUEST,
                        ],
                    )
            except aiohttp.ClientError as e:
                logger.warning("Opa connection error: {err}", err=describe_error(e))
                raise

    @override
    @retry(**RETRY_CONFIG)
    async def get_policy(self, policy_id: str) -> str | None:
        async with self._opa_session() as session:
            try:
                options = await self._request_options(await self._get_auth_headers())

                async with session.get(
                    f"{self._opa_url}/policies/{_policy_path(policy_id)}",
                    **options,
                    **self._ssl_context_kwargs,
                ) as opa_response:
                    if opa_response.status == status.HTTP_404_NOT_FOUND:
                        return None
                    await _refuse_other_statuses(opa_response, [status.HTTP_200_OK])
                    result = await opa_response.json()
                    # OPA's reply carries the module's text in result.raw
                    return cast("str | None", result.get("result", {}).get("raw", None))
            except aiohttp.ClientError as e:
                logger.warning("Opa connection error: {err}", err=describe_error(e))
                raise

    @retry(**RETRY_CONFIG)
    async def get_policies(self) -> dict[str, str]:
        """Return the policy modules in OPA by id, without OPA's own and the health check."""
        async with self._opa_session() as session:
            try:
                options = await self._request_options(await self._get_auth_headers())

                async with session.get(
                    f"{self._opa_url}/policies",
                    **options,
                    **self._ssl_context_kwargs,
                ) as opa_response:
                    await _refuse_other_statuses(opa_response, [status.HTTP_200_OK])
                    result = await opa_response.json()
                    return OpaClient._extract_modules_from_policies_json(result)
            except aiohttp.ClientError as e:
                logger.warning("Opa connection error: {err}", err=describe_error(e))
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
                "Ignoring deleting policy - {}, set in POLICY_STORE_POLICY_PATHS_TO_IGNORE.",
                policy_id,
            )
            return None

        async with self._opa_session() as session:
            try:
                options = await self._request_options(await self._get_auth_headers())

                async with session.delete(
                    f"{self._opa_url}/policies/{_policy_path(policy_id)}",
                    **options,
                    **self._ssl_context_kwargs,
                ) as opa_response:
                    return await proxy_response_unless_invalid(
                        opa_response,
                        accepted_status_codes=[
                            status.HTTP_200_OK,
                            # No point in immediate retry: another module still needs it, or OPA
                            # protects its package
                            status.HTTP_400_BAD_REQUEST,
                            status.HTTP_404_NOT_FOUND,
                        ],
                    )
            except aiohttp.ClientError as e:
                logger.warning("Opa connection error: {err}", err=describe_error(e))
                raise

    @override
    async def get_policy_module_ids(self) -> list[str]:
        return list(await self.get_policies())

    @staticmethod
    def _extract_modules_from_policies_json(result: dict[str, Any]) -> dict[str, str]:
        """Return all module ids in OPA cache, except the ones left out below.

        Left out are:
        - skipped module ids (i.e: our health check policy)
        - all modules with package name starting with "system" (special OPA policies)
        """
        policies: list[dict[str, Any]] = result.get("result", [])
        builtin_modules = [opal_client_config.OPA_HEALTH_CHECK_POLICY_PATH]

        modules: dict[str, str] = {}
        for policy in policies:
            module_id = policy.get("id", None)
            module_raw = policy.get("raw", "")
            package_name = get_rego_package(module_raw)

            if module_id is None:
                continue

            if package_name is not None and package_name.startswith("system."):
                continue

            if module_id in builtin_modules:
                continue

            modules[module_id] = module_raw

        return modules

    @override
    @affects_transaction
    async def set_policies(self, bundle: PolicyBundle, transaction_id: str | None = None) -> None:
        if bundle.old_hash is None:
            return await self._set_policies_from_complete_bundle(bundle)
        return await self._set_policies_from_delta_bundle(bundle)

    @staticmethod
    async def _attempt_operations_with_postponed_failure_retry(
        ops: Sequence[Callable[[], Awaitable[Response | None]]],
    ) -> None:
        """Attempt to execute the given operations in the given order.

        Failed operations are tried again at the end (recursively). This
        overcomes issues of misordering (e.g. setting a renamed policy before
        deleting the old one, or setting a policy before its dependencies, or
        deleting one before the policies that use it)
        """
        while True:
            failed_ops: list[Callable[[], Awaitable[Response | None]]] = []
            failure_msgs: list[str] = []
            for op in ops:
                # Only expected errors are retried (such as 400), so exceptions are not caught
                response = await op()
                if response and response.status_code != status.HTTP_200_OK:
                    # Delay error logging until we know retrying won't help
                    failure_msgs.append(
                        f"Failed policy operation. status: {response.status_code}, "
                        f"body: {bytes(response.body).decode()}"
                    )
                    failed_ops.append(op)

            if len(failed_ops) == 0:
                # all ops succeeded
                return

            if len(failed_ops) == len(ops):
                # all ops failed on this iteration, no point at retrying
                for failure_msg in failure_msgs:
                    logger.error(failure_msg)

                msg = "Giving up setting / deleting failed modules to OPA"
                raise RuntimeError(msg)

            ops = failed_ops  # retry failed ops

    async def _set_module(self, module_id: str, code: str) -> Response | None:
        """Write a module; if OPA refuses it for its package, the answer says what to do."""
        response = await self.set_policy(policy_id=module_id, policy_code=code)
        if response is None or not _refused_for_package(response):
            return response
        package = get_rego_package(code)
        return Response(
            status_code=response.status_code,
            content=f"OPA protects the package of the policy module {module_id} (package "
            f"{package}) from its Policy API. Load the module when OPA starts (for the inline "
            'OPA, "files" in OPAL_INLINE_OPA_CONFIG) and list it in '
            f"OPAL_POLICY_STORE_POLICY_PATHS_TO_IGNORE, or {_how_to_allow(package)}",
        )

    async def _delete_bundle_module(self, module_id: str) -> Response | None:
        """Delete a module a bundle no longer has; one OPA does not have is deleted already."""
        response = await self.delete_policy(policy_id=module_id)
        if response is None or response.status_code == status.HTTP_404_NOT_FOUND:
            return None
        if _refused_for_package(response):
            # OPA takes no such module from a bundle, so it is one that OPA loaded when it started
            logger.info("OPA keeps the policy module {}, which it loaded at its start", module_id)
            return None
        return response

    async def _set_policies_from_complete_bundle(self, bundle: PolicyBundle) -> None:
        module_ids_in_store: set[str] = set(await self.get_policy_module_ids())
        module_ids_in_bundle: set[str] = {module.path for module in bundle.policy_modules}
        module_ids_to_delete: set[str] = module_ids_in_store.difference(module_ids_in_bundle)

        async with self._lock:
            restarts = self._engine_restarts
            # save bundled policy *static* data into store
            try:
                await self._store_data_files(bundle)
            except Exception as error:
                # OPA would refuse the file in the next bundle too: no patch is to wait for it
                if not store_may_recover(error):
                    self._note_data_files_since(restarts)
                raise
            self._note_data_files_since(restarts)

            await OpaClient._attempt_operations_with_postponed_failure_retry(
                # save bundled policies into store
                [
                    functools.partial(self._set_module, module.path, module.rego)
                    for module in BundleUtils.sorted_policy_modules_to_load(bundle)
                ]
                + [
                    # remove policies from the store that are not in the bundle (because this bundle
                    # is "complete", i.e: contains all policy modules for a given hash)
                    # Note: config.POLICY_STORE_POLICY_PATHS_TO_IGNORE can leave some in place
                    functools.partial(self._delete_bundle_module, module_id)
                    for module_id in sorted(module_ids_to_delete)
                ]
            )

            # save policy version (hash) into store
            self._data_files.bundle_stored()
            self._policy_version = bundle.hash

    def _note_data_files_since(self, restarts: int) -> None:
        """Notes that OPA got the data files, if it has not restarted since it had ``restarts``."""
        if self._engine_restarts == restarts:
            self._transaction_state.note_data_files()

    async def _set_policies_from_delta_bundle(self, bundle: PolicyBundle) -> None:
        async with self._lock:
            # save bundled policy *static* data into store
            await self._store_data_files(bundle)

            await OpaClient._attempt_operations_with_postponed_failure_retry(
                # save bundled policies into store
                [
                    functools.partial(self._set_module, module.path, module.rego)
                    for module in BundleUtils.sorted_policy_modules_to_load(bundle)
                ]
                + [
                    # remove deleted policies from store
                    functools.partial(self._delete_bundle_module, str(module_id))
                    for module_id in BundleUtils.sorted_policy_modules_to_delete(bundle)
                ]
            )

            # save policy version (hash) into store
            self._data_files.bundle_stored()
            self._policy_version = bundle.hash

    @classmethod
    def _safe_data_module_path(cls, path: str) -> str:
        if not path or path == ".":
            return ""

        if not path.startswith("/"):
            return f"/{path}"

        return path

    async def _store_data_files(self, bundle: PolicyBundle) -> None:
        """Writes what a bundle changes in the data files, and leaves the data of others."""
        # parsing large files takes long: not on the event loop, nor while data updates wait
        files = await asyncio.to_thread(read_data_files, bundle)
        updates = self._data_files.take(bundle, files)
        while (update := await asyncio.to_thread(lambda: next(updates, None))) is not None:
            await self._store_data_files_at(update)
        self._data_files.data_stored()

    async def _store_data_files_at(self, update: DataFilesUpdate) -> None:
        """Writes the data files of one folder, and holds its lock until the last attempt.

        Between two attempts a data update could be erased by the next one, or leave OPA and the
        client's copy with different data.
        """
        async with self._lock_data(update.path):
            await self._write_data_files(update)

    @retry(**RETRY_CONFIG)
    async def _write_data_files(self, update: DataFilesUpdate) -> None:
        path = update.path
        # The folders asked about, and whether OPA lacked them, so that they were written whole
        folders: dict[DataPath, bool] = {}
        if self._data_files.may_be_absent(update) and await self._store_if_absent(
            update, path, folders
        ):
            return
        keys = await self._read_unknown_keys(path) if update.is_new else {}
        # OPA has the folder, which others made: only OPA can tell which keys are new there
        present = await self._read_present_keys(update) if path in folders else {}
        changes = await asyncio.to_thread(self._data_files.changes, update, keys, present)
        if changes != [DataChange(path, update.document)]:
            await self._store_changes(update, changes, folders)
            return
        with self._files_write([path]):
            if update.document is ABSENT:
                await self._delete_data(data_url_path(path))
            else:
                await self._put_data(data_url_path(path), update.document)

    async def _read_unknown_keys(self, path: DataPath) -> dict[str, Any]:
        """The keys that OPA has at ``path``, each with those under it, where not all are known."""
        if not self._data_files.has_unknown_keys(path):
            return {}
        found = await self._get_keys(
            path,
            consequence="older data may stay there, next to the data files' and that of data "
            "updates",
        )
        if found is None:
            return {}
        return {key: await self._read_unknown_keys((*path, key)) for key in found[path]}

    async def _read_present_keys(self, update: DataFilesUpdate) -> dict[DataPath, frozenset[str]]:
        """The keys that OPA has where the files bring objects that are new there.

        An object that OPA lacks is then written whole: OPA would refuse its values one by one, as
        it lacks their folder. It asks one level at a time, in one query for each.
        """
        present: dict[DataPath, frozenset[str]] = {}
        found: dict[DataPath, list[str]] | None = None
        while folders := await asyncio.to_thread(self._data_files.folders_to_ask, update, found):
            found = await self._get_keys(
                update.path,
                [folder[len(update.path) :] for folder in folders],
                consequence="the data files' new objects there are written value by value, which "
                "takes long for large ones",
            )
            if found is None:
                break
            present.update((folder, frozenset(keys)) for folder, keys in found.items())
        return present

    async def _get_keys(
        self, path: DataPath, folders: Sequence[DataPath] = ((),), *, consequence: str
    ) -> dict[DataPath, list[str]] | None:
        """The keys that OPA has in folders at ``path`` or under it, those of rules too.

        Args:
            path: The path of the folders.
            folders: Their paths under ``path``, all of one length.
            consequence: What follows when OPA cannot tell, for the warning that says so.

        Returns:
            The keys by the path of their folder, none for a folder that OPA lacks, or None when
            OPA cannot tell.
        """
        above = "".join(f"[{json.dumps(key)}]" for key in path)
        under = "".join(f"[input[i][{index}]]" for index in range(len(folders[0])))
        query: dict[str, object] = {"query": f"_ = data{above}{under}[key]"}
        if under:
            query["input"] = folders
        async with self._opa_session() as session:
            try:
                headers = await self._get_auth_headers()
                headers["Content-Type"] = "application/json"
                options = await self._request_options(headers)
                async with session.post(
                    f"{self._opa_url}/query",
                    data=_request_body(json.dumps(query)),
                    **options,
                    timeout=aiohttp.ClientTimeout(total=_KEYS_TIMEOUT_SECONDS),
                    **self._ssl_context_kwargs,
                ) as opa_response:
                    await _refuse_other_statuses(opa_response, [status.HTTP_200_OK])
                    result = (await opa_response.json()).get("result", [])
            except (TimeoutError, UnexpectedStatusError) as e:
                # 500 is the answer when a rule at the path fails, so trying again would not help
                if getattr(e, "status", 0) > status.HTTP_500_INTERNAL_SERVER_ERROR:
                    raise
                logger.warning(
                    "OPA did not tell which keys it has under {path}, so {consequence}: {err}",
                    path=data_url_path(path) or "/",
                    consequence=consequence,
                    err=describe_error(e),
                )
                return None
            except aiohttp.ClientError as e:
                logger.warning("Opa connection error: {err}", err=describe_error(e))
                raise
        found: dict[DataPath, list[str]] = {(*path, *folder): [] for folder in folders}
        for row in result:
            # those of a list are numbers
            if isinstance(row["key"], str):
                found[(*path, *folders[row.get("i", 0)])].append(row["key"])
        return found

    @contextlib.contextmanager
    def _files_write(self, paths: Sequence[DataPath]) -> Generator[None]:
        """Notes that the data files wrote at the paths, also when OPA's answer was lost."""
        try:
            yield
        except UnexpectedStatusError as e:
            if e.status < status.HTTP_500_INTERNAL_SERVER_ERROR:
                # OPA refused the request, and took nothing of it
                paths = ()
            raise
        finally:
            for path in paths:
                self._data_files.files_wrote(path)

    async def _store_changes(
        self, update: DataFilesUpdate, all_changes: list[DataChange], folders: dict[DataPath, bool]
    ) -> None:
        """Writes changes of the data files among data that others wrote."""
        patched = (change for change in all_changes if not change.only_if_absent)
        for batch in _patch_batches(patched):
            # the others went with a folder that was written whole
            kept = [
                (change, action)
                for change, action in batch
                if not self._is_under(change.path, folders)
            ]
            if not kept:
                continue
            changes = [change for change, _action in kept]
            try:
                await self._patch_changes(changes, [action for _change, action in kept])
            except UnexpectedStatusError as e:
                if e.status != status.HTTP_404_NOT_FOUND:
                    raise
                # OPA took none of them, since it lacks a folder of one, or a key to remove
                for change in changes:
                    if change.value is ABSENT:
                        await self._remove_if_there(change)
                    else:
                        await self._store_with_folders(update, change, folders)
        for change in all_changes:
            if change.only_if_absent:
                await self._store_with_folders(update, change, folders)

    @staticmethod
    def _is_under(path: DataPath, folders: dict[DataPath, bool]) -> bool:
        """Whether the path is under one of the folders that were written whole."""
        return any(folders.get(path[:end]) for end in range(len(path)))

    async def _patch_changes(
        self, changes: Sequence[DataChange], actions: Sequence[str] | None = None
    ) -> None:
        """Writes the changes in one request, with their JSON-patch actions if encoded already."""
        if actions is None:
            actions = [json.dumps(change.as_patch_action()) for change in changes]
        with self._files_write([change.path for change in changes]):
            await self._patch_data("", f"[{','.join(actions)}]")
        for change in changes:
            self._copy_change(change)

    def _copy_change(self, change: DataChange) -> None:
        if self._policy_data_cache is None:
            return
        if change.value is ABSENT:
            self._policy_data_cache.delete(data_url_path(change.path))
        else:
            # a copy, since later writes change it in place
            self._policy_data_cache.set(data_url_path(change.path), deepcopy(change.value))

    async def _remove_if_there(self, change: DataChange) -> None:
        try:
            await self._patch_changes([change])
        except UnexpectedStatusError as e:
            if e.status != status.HTTP_404_NOT_FOUND:
                raise
            # OPA may have removed it in an attempt whose answer was lost
            self._copy_change(change)

    async def _store_with_folders(
        self, update: DataFilesUpdate, change: DataChange, folders: dict[DataPath, bool]
    ) -> None:
        """Writes a change, or the outermost folder above it that OPA lacks, whole."""
        path = update.path
        try:
            for end in range(len(update.path), len(change.path)):
                path = change.path[:end]
                if await self._store_if_absent(update, path, folders):
                    return
            path = change.path
            if change.only_if_absent:
                await self._store_if_absent(update, path, folders)
            else:
                await self._patch_changes([change])
        except UnexpectedStatusError as e:
            if e.status != status.HTTP_404_NOT_FOUND or path == update.path:
                raise
            # others put a value there that is no object, so that it can hold no key
            folder = path[:-1]
            with self._files_write([folder]):
                await self._put_data(data_url_path(folder), update.value_at(folder))
            folders[folder] = True

    async def _store_if_absent(
        self, update: DataFilesUpdate, path: DataPath, folders: dict[DataPath, bool]
    ) -> bool:
        """Writes all that the data files have at ``path``, and returns whether OPA lacked it."""
        if path not in folders:
            url_path = data_url_path(path)
            # Empty first: if the answer is lost, it is not known whether others have the folder,
            # but then nothing in it is the files'
            try:
                response = await self._put_data(url_path, {}, only_if_absent=True)
            except BaseException:
                self._data_files.may_be_lost(update)
                raise
            folders[path] = response.status_code != status.HTTP_304_NOT_MODIFIED
            if folders[path]:
                with self._files_write([path]):
                    await self._put_data(url_path, update.value_at(path))
        return folders[path]

    def _lock_data(self, path: DataPath) -> AbstractAsyncContextManager[object]:
        return self._data_lock.lock(data_url_path(path))

    def _note_data_update(self, path: DataPath) -> None:
        # without policy updates there are no data files that the data could be among
        if self._policy_updater_enabled:
            self._data_files.others_wrote(path)

    @override
    @affects_transaction
    @retry(**RETRY_CONFIG)
    async def set_policy_data(
        self,
        policy_data: JsonableValue,
        path: str = "",
        transaction_id: str | None = None,
    ) -> Response:
        path = self._safe_data_module_path(path)
        keys = parse_data_path(path)
        # in a thread: a large document takes seconds
        data = await asyncio.to_thread(
            policy_store_json, policy_data if keys else wrap_root_list(policy_data)
        )
        async with self._lock_data(keys):
            response = await self._put_data(path, data)
            self._note_data_update(keys)
            return response

    async def _put_data(self, path: str, data: object, *, only_if_absent: bool = False) -> Response:
        """Puts ``data`` in place of all that OPA has at ``path``.

        Or, with ``only_if_absent``, where it has nothing: otherwise its status is 304.
        """
        async with self._opa_session() as session:
            try:
                headers = await self._get_auth_headers()
                headers["Content-Type"] = "application/json"
                if only_if_absent:
                    headers["If-None-Match"] = "*"
                body = json.dumps(data)
                options = await self._request_options(headers)
                async with session.put(
                    f"{self._opa_url}/data{path}",
                    data=_request_body(body),
                    **options,
                    **self._ssl_context_kwargs,
                ) as opa_response:
                    response = await proxy_response_unless_invalid(
                        opa_response,
                        accepted_status_codes=[
                            status.HTTP_204_NO_CONTENT,
                            status.HTTP_304_NOT_MODIFIED,
                        ],
                    )
                    is_written = response.status_code != status.HTTP_304_NOT_MODIFIED
                    if self._policy_data_cache and is_written:
                        self._policy_data_cache.set(path, json.loads(body))
                    return response
            except aiohttp.ClientError as e:
                logger.warning("Opa connection error: {err}", err=describe_error(e))
                raise

    @affects_transaction
    @retry(**_PATCH_RETRY_CONFIG)
    async def patch_policy_data(
        self,
        policy_data: JsonableValue,
        path: str = "",
        transaction_id: str | None = None,  # noqa: ARG002  # the transaction proxy passes it
        *,
        data_may_come: bool = True,  # noqa: ARG002  # _PATCH_RETRY_CONFIG reads it
    ) -> Response:
        """Apply the JSON-patch actions ``policy_data`` at ``path`` of OPA's data.

        With ``data_may_come``, a patch of data that OPA lacks is made again, with the attempts of
        OPAL_POLICY_STORE_CONN_RETRY: the data may arrive a moment later.
        """
        path = self._safe_data_module_path(path)
        actions = await asyncio.to_thread(policy_store_json, policy_data)
        async with self._lock_data(parse_data_path(path)):
            response = await self._patch_data(path, json.dumps(actions))
            # OPA took it, so it is a list of JSON-patch actions
            taken = cast("list[dict[str, Any]]", actions)
            if self._policy_data_cache:
                self._policy_data_cache.patch(path, taken)
            for action in taken:
                self._note_data_update(parse_action_path(path, action.get("path", "")))
            return response

    async def _patch_data(self, path: str, actions: str) -> Response:
        """Applies JSON-patch actions, encoded already, at ``path`` of OPA's data."""
        async with self._opa_session() as session:
            try:
                headers = await self._get_auth_headers()
                headers["Content-Type"] = "application/json-patch+json"
                options = await self._request_options(headers)

                async with session.patch(
                    f"{self._opa_url}/data{path}",
                    data=_request_body(actions),
                    **options,
                    **self._ssl_context_kwargs,
                ) as opa_response:
                    return await proxy_response_unless_invalid(
                        opa_response,
                        accepted_status_codes=[
                            status.HTTP_204_NO_CONTENT,
                            status.HTTP_304_NOT_MODIFIED,
                        ],
                    )
            except aiohttp.ClientError as e:
                logger.warning("Opa connection error: {err}", err=describe_error(e))
                raise

    @override
    @affects_transaction
    @retry(**RETRY_CONFIG)
    async def delete_policy_data(
        self, path: str = "", transaction_id: str | None = None
    ) -> Response:
        path = self._safe_data_module_path(path)
        keys = parse_data_path(path)
        async with self._lock_data(keys):
            response = await self._delete_data(path)
            self._note_data_update(keys)
            return response

    async def _delete_data(self, path: str) -> Response:
        if not path:
            return await self._put_data(path, {})

        async with self._opa_session() as session:
            try:
                options = await self._request_options(await self._get_auth_headers())

                async with session.delete(
                    f"{self._opa_url}/data{path}",
                    **options,
                    **self._ssl_context_kwargs,
                ) as opa_response:
                    response = await proxy_response_unless_invalid(
                        opa_response,
                        accepted_status_codes=[
                            status.HTTP_204_NO_CONTENT,
                            status.HTTP_404_NOT_FOUND,
                        ],
                    )
                    if self._policy_data_cache:
                        self._policy_data_cache.delete(path)
                    return response
            except aiohttp.ClientError as e:
                logger.warning("Opa connection error: {err}", err=describe_error(e))
                raise

    @override
    @retry(**RETRY_CONFIG)
    async def get_data(self, path: str) -> object:
        """Wraps opa's "GET /data" api that extracts base data documents from opa cache.

        NOTE: opa always returns 200 and empty dict (for valid input) even if the data does
        not exist.

        returns a dict (parsed json).
        """
        # function accepts paths that start with / and also path that do not start with /
        if path != "" and not path.startswith("/"):
            path = "/" + path
        try:
            options = await self._request_options(await self._get_auth_headers())

            async with (
                self._opa_session() as session,
                session.get(
                    f"{self._opa_url}/data{path}",
                    **options,
                    **self._ssl_context_kwargs,
                ) as opa_response,
            ):
                json_response = await opa_response.json()
                return json_response.get("result", {})
        except aiohttp.ClientError as e:
            logger.warning("Opa connection error: {err}", err=describe_error(e))
            raise

    @override
    @retry(**RETRY_CONFIG)
    async def get_data_with_input(self, path: str, input: BaseModel) -> Response:
        """Evaluates a data document against an input.

        that is how OPA "runs queries".

        see explanation how opa evaluate documents:
        https://www.openpolicyagent.org/docs/latest/philosophy/#the-opa-document-model

        see api reference:
        https://www.openpolicyagent.org/docs/latest/rest-api/#get-a-document-with-input
        """
        # opa data api format needs the input to sit under "input".
        # ``mode="json"`` because this dump is handed to json.dumps below and
        # ``input`` is caller-supplied: this is a public extension point, so the
        # model may carry enums or other non-JSON types. pydantic v1's ``.dict()``
        # unwrapped those at dump time; v2's python mode does not, which would
        # raise TypeError here for a caller whose model worked before.
        opa_input = {"input": input.model_dump(mode="json")}
        path = path.removeprefix("/")
        try:
            headers = await self._get_auth_headers()
            headers["Content-Type"] = "application/json"
            options = await self._request_options(headers)

            async with (
                self._opa_session() as session,
                session.post(
                    f"{self._opa_url}/data/{path}",
                    data=_request_body(json.dumps(opa_input)),
                    **options,
                    **self._ssl_context_kwargs,
                ) as opa_response,
            ):
                return await proxy_response(opa_response)
        except aiohttp.ClientError as e:
            logger.warning("Opa connection error: {err}", err=describe_error(e))
            raise

    @override
    @retry(**RETRY_CONFIG)
    async def init_healthcheck_policy(self, policy_id: str, policy_code: str) -> Response | None:
        self._transaction_state_writer = OpaTransactionLogPolicyWriter(
            policy_store=self,
            policy_id=policy_id,
            policy_template=policy_code,
        )
        return await self._write_transaction_state()

    @retry(**RETRY_CONFIG)
    async def _write_transaction_state(self) -> Response | None:
        """Writes the health check policy, if it is enabled, with the state as it is at each try.

        OPA can restart between two tries, and is not ready then.
        """
        if self._transaction_state_writer is None:
            return None
        async with self._transaction_state_lock:
            return await self._transaction_state_writer.persist(self._transaction_state)

    @override
    @retry(**RETRY_CONFIG)
    async def log_transaction(self, transaction: StoreTransaction) -> Response | None:
        self._transaction_state.process_transaction(transaction)

        if self._transaction_state_writer:
            try:
                return await self._write_transaction_state()
            except Exception as e:  # noqa: BLE001  # best effort: the failure is logged
                # The writes to transaction log in OPA cache are not done a protected
                # transaction context. If they fail, we do nothing special.
                transaction_data = json.dumps(transaction, indent=4, sort_keys=True, default=str)
                # No traceback: it would print the raw error describe_error redacts.
                logger.error(  # noqa: TRY400
                    "Cannot write to OPAL transaction log, transaction id={id}, error={err} "
                    "with data={data}",
                    id=transaction.id,
                    err=describe_error(e),
                    data=transaction_data,
                )
        return None

    @override
    async def is_ready(self) -> bool:
        return self._transaction_state.ready

    @override
    async def is_policy_ready(self) -> bool:
        return self._transaction_state.policy_ready

    @override
    def forget_ready(self) -> bool:
        was_ready = self._transaction_state.ready
        self._transaction_state.forget_ready()
        self._engine_restarts += 1
        return was_ready

    @override
    def awaits_policy(self) -> bool:
        return self._policy_updater_enabled and not self._transaction_state.has_data_files

    @override
    async def wait_for_policy(self) -> None:
        await self._transaction_state.wait_for_data_files()

    @override
    async def is_healthy(self) -> bool:
        # `_transaction_state.healthy` already factors in the engine reachability
        # flag maintained by the background liveness probe, so /healthy reflects
        # both the success of the last server -> policy-store transaction and the
        # live responsiveness of the policy store.
        return self._transaction_state.healthy

    @property
    @override
    def _probe_log_label(self) -> str:
        return "OPA"

    @override
    async def _probe_engine_reachable(self, session: aiohttp.ClientSession) -> bool:
        """Issue a single GET against OPA's `/health` endpoint via the long-lived session.

        The session is the one owned by `LivenessProbeMixin`.
        OPA's `/health` is unauthenticated by default, so the probe
        sends no auth headers — keeping the reachability sample
        independent of the OAuth / token issuer.
        """
        # `_opa_url` carries the `/v1` API prefix; the health endpoint sits
        # at the root, so strip the suffix and any trailing slash explicitly.
        opa_base_url = self._opa_url.rstrip("/").removesuffix("/v1")
        health_url = f"{opa_base_url}/health"
        async with session.get(health_url, **self._ssl_context_kwargs) as response:
            return status.HTTP_200_OK <= response.status < status.HTTP_300_MULTIPLE_CHOICES

    @override
    def _set_engine_reachable(self, *, value: bool) -> None:
        self._transaction_state.set_engine_reachable(value)

    @override
    def _get_engine_reachable(self) -> bool:
        return self._transaction_state.engine_reachable

    @override
    async def get_instance_id(self) -> str:
        """OPA's instance id: ``labels.id`` of its configuration, a new one each time OPA starts.

        OPA makes the id up at random when it starts and sets it itself, so its configuration
        cannot set another. Another id is another OPA process, which starts with an empty store
        unless it keeps it on disk. One request, with the policy store's credentials, like the
        client's other requests to OPA.

        Raises:
            UnexpectedStatusError: OPA answered with another status than 200, as 401 when its
                authorization policy does not allow ``GET /v1/config``.
            ValueError: the answer is not JSON, or has no ``result.labels.id``.
            aiohttp.ClientError: OPA did not answer.
            TimeoutError: OPA did not answer within ``_CONFIG_TIMEOUT_SECONDS``.
        """
        options = await self._request_options(await self._get_auth_headers())
        async with (
            self._opa_session() as session,
            session.get(
                f"{self._opa_url}/config",
                **options,
                timeout=aiohttp.ClientTimeout(total=_CONFIG_TIMEOUT_SECONDS),
                **self._ssl_context_kwargs,
            ) as opa_response,
        ):
            await _refuse_other_statuses(opa_response, [status.HTTP_200_OK])
            answer = json.loads(await opa_response.read())
        result = answer.get("result") if isinstance(answer, dict) else None
        labels = result.get("labels") if isinstance(result, dict) else None
        instance_id = labels.get("id") if isinstance(labels, dict) else None
        if not isinstance(instance_id, str) or not instance_id:
            msg = "OPA's configuration (GET /v1/config) has no instance id in result.labels.id"
            raise ValueError(msg)
        return instance_id

    @override
    async def full_export(self, writer: AsyncTextIOWrapper) -> None:
        if self._policy_data_cache is None:
            msg = (
                "The OPA client keeps no copy of the data to export: set "
                "OPAL_OFFLINE_MODE_ENABLED, or build it with cache_policy_data=True"
            )
            raise RuntimeError(msg)
        # so that a bundle is not written meanwhile
        async with self._lock:
            policies = await self.get_policies()
            data = self._policy_data_cache.get_data()
        await writer.write(json.dumps({"policies": policies, "data": data}, default=str))

    @override
    async def full_import(self, reader: AsyncTextIOWrapper) -> None:
        restarts = self._engine_restarts
        import_data = json.loads(await reader.read())

        # first, so that it does not replace what is written while the policies are
        async with self._lock:
            await self._restore_data(import_data["data"])

        await OpaClient._attempt_operations_with_postponed_failure_retry(
            [
                functools.partial(self._set_module, module_id, raw)
                for module_id, raw in import_data["policies"].items()
            ]
        )

        if self._engine_restarts != restarts:
            return  # the engine lost a part of it
        self._transaction_state.note_loaded_backup()
        await self._write_state_after_backup("was loaded")

    def expect_backup(self) -> None:
        """Notes that a backup comes next: with policy updates off, ready waits for it."""
        self._transaction_state.expect_backup(expected=True)

    async def skip_backup(self) -> None:
        """Notes that the expected backup does not come, so that ready no longer waits for it."""
        self._transaction_state.expect_backup(expected=False)
        await self._write_state_after_backup("was skipped")

    async def _write_state_after_backup(self, outcome: str) -> None:
        try:
            await self._write_transaction_state()
        except Exception as e:  # noqa: BLE001  # logged: the state holds all the same
            logger.error(  # noqa: TRY400  # no traceback, as in log_transaction
                "Could not write the health check policy after the backup {outcome}: {err}. The "
                "next update writes it again.",
                outcome=outcome,
                err=describe_error(e),
            )

    @retry(**RETRY_CONFIG)
    async def _restore_data(self, exported: JsonableValue) -> None:
        """Replaces all data in OPA: with the client's copy, or ``exported`` if it has none yet.

        The copy has what was written since the export, so an OPA that restarted gets that too.
        """
        async with self._lock_data(()):
            copy = self._policy_data_cache
            if copy is not None and copy.is_written:
                await self._put_data("", copy.get_data())
                return
            await self._put_data("", policy_store_json(wrap_root_list(exported)))
            # what of it the data files wrote is not known
            self._data_files = StoredDataFiles()
