"""Fetches data with a call to a fastapi_websocket_rpc server."""

from functools import partial
from typing import Any, ClassVar, override

from fastapi_websocket_rpc.rpc_methods import RpcMethodsBase
from fastapi_websocket_rpc.websocket_rpc_client import WebSocketRpcClient
from opal_common.fetcher.events import FetcherConfig, FetchEvent
from opal_common.fetcher.fetch_provider import BaseFetchProvider
from opal_common.fetcher.fetch_targets import (
    EntryFetchGuard,
    FetchTargetRefusedError,
    check_resolved,
)
from opal_common.fetcher.logger import get_logger
from opal_common.http_utils import redact_url
from websockets.asyncio.client import ClientConnection
from websockets.client import ClientProtocol  # noqa: TC002  # inspect.signature evaluates signatures at runtime
from websockets.proxy import get_proxy
from websockets.uri import parse_uri

logger = get_logger("rpc_fetch_provider")


class _GuardedConnection(ClientConnection):
    """A websockets client connection that refuses an address the entry guard refuses.

    It refuses before its opening handshake is sent: the connection, and each redirect
    websockets follows, looks the host up again after _check_target did. A connection to a
    proxy is not checked: the proxy resolves the entry's host.
    """

    def __init__(self, protocol: ClientProtocol, *, guard: EntryFetchGuard, **kwargs: Any) -> None:
        super().__init__(protocol, **kwargs)
        self._guard = guard

    @override
    async def handshake(self, *args: Any, **kwargs: Any) -> None:
        uri = self.protocol.uri
        if get_proxy(uri) is None:
            peer = self.transport.get_extra_info("peername")
            refusal = (
                await self._guard.refused_addresses(uri.host, peer[1], [peer[0]])
                if peer
                else "the address connected to could not be read"
            )
            if refusal is not None:
                raise FetchTargetRefusedError(refusal)
        await super().handshake(*args, **kwargs)


class FastApiRpcFetchConfig(FetcherConfig):
    """Config for FastApiRpcFetchConfig's Adding HTTP headers."""

    # ``rpc_arguments`` may carry credentials - mask it in repr/str.
    _redacted_repr_fields: ClassVar[set[str]] = {"rpc_arguments"}

    rpc_method_name: str
    rpc_arguments: dict[Any, Any]


class FastApiRpcFetchEvent(FetchEvent):
    """A fetch event for FastApiRpcFetchProvider, with the RPC call to make."""

    fetcher: str = "FastApiRpcFetchProvider"
    # a pydantic subclass narrows the field to the provider's own config model
    config: FastApiRpcFetchConfig  # ty: ignore[incompatible-attribute-override]


class FastApiRpcFetchProvider(BaseFetchProvider):
    """Fetches data with a call to a fastapi_websocket_rpc server."""

    def __init__(self, event: FastApiRpcFetchEvent) -> None:
        self._event: FastApiRpcFetchEvent
        super().__init__(event)

    @override
    def parse_event(self, event: FetchEvent) -> FastApiRpcFetchEvent:
        """The event as a FastApiRpcFetchEvent, its config validated as a FastApiRpcFetchConfig."""
        return FastApiRpcFetchEvent(**event.model_dump(exclude={"config"}), config=event.config)

    @override
    async def _fetch_(self) -> object:
        if self._event is None:
            msg = "FastApiRpcFetchEvent not provided for FastApiRpcFetchProvider"
            raise AssertionError(msg)
        try:
            await self._check_target()
            return await self._call()
        except FetchTargetRefusedError as refusal:
            logger.warning("Refused to fetch %s: %s", redact_url(self._url), refusal)
            raise

    async def _check_target(self) -> None:
        """With an entry guard, refuse the URL as written, and the addresses its host resolves to.

        The addresses its host resolves to now, unless a proxy resolves its host.
        """
        if self._entry_guard is None:
            return
        refusal = self._entry_guard.refused_url(self._url)
        if refusal is not None:
            raise FetchTargetRefusedError(refusal)
        uri = parse_uri(self._url)
        if get_proxy(uri) is None:
            await check_resolved(self._entry_guard, uri.host, uri.port)

    async def _call(self) -> object:
        args = self._event.config.rpc_arguments
        method = self._event.config.rpc_method_name
        # Note: ``args`` (rpc_arguments) may carry credentials - never log it.
        logger.info(
            "%s fetching from %s with RPC call %s",
            self.__class__.__name__,
            redact_url(self._url),
            method,
        )
        # keyword arguments WebSocketRpcClient hands to websockets.connect
        connect_kwargs: dict[str, Any] = {}
        if self._entry_guard is not None:
            connect_kwargs["create_connection"] = partial(
                _GuardedConnection, guard=self._entry_guard
            )
        async with WebSocketRpcClient(
            self._url,
            # we don't expose anything to the server
            RpcMethodsBase(),
            default_response_timeout=4,
            # one connection attempt per fetch attempt: the event's retry
            # config (see BaseFetchProvider.fetch) bounds the attempts
            retry_config=False,
            **connect_kwargs,
        ) as client:
            return await client.call(method, args)
