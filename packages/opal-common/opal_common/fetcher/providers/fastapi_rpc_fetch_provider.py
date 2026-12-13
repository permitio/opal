"""Fetches data with a call to a fastapi_websocket_rpc server."""

from functools import partial
from typing import Any, ClassVar, Set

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
from websockets.client import ClientProtocol
from websockets.proxy import get_proxy
from websockets.uri import parse_uri

logger = get_logger("rpc_fetch_provider")


class _GuardedConnection(ClientConnection):
    """A websockets client connection that refuses, before its opening
    handshake is sent, an address the entry guard refuses: the connection,
    and each redirect websockets follows, looks the host up again after
    _check_target did. A connection to a proxy is not checked: the proxy
    resolves the entry's host."""

    def __init__(
        self, protocol: ClientProtocol, *, guard: EntryFetchGuard, **kwargs: Any
    ) -> None:
        super().__init__(protocol, **kwargs)
        self._guard = guard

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
    _redacted_repr_fields: ClassVar[Set[str]] = {"rpc_arguments"}

    rpc_method_name: str
    rpc_arguments: dict


class FastApiRpcFetchEvent(FetchEvent):
    fetcher: str = "FastApiRpcFetchProvider"
    config: FastApiRpcFetchConfig


class FastApiRpcFetchProvider(BaseFetchProvider):
    def __init__(self, event: FastApiRpcFetchEvent) -> None:
        self._event: FastApiRpcFetchEvent
        super().__init__(event)

    def parse_event(self, event: FetchEvent) -> FastApiRpcFetchEvent:
        return FastApiRpcFetchEvent(
            **event.model_dump(exclude={"config"}), config=event.config
        )

    async def _fetch_(self):
        assert self._event is not None, (
            "FastApiRpcFetchEvent not provided for FastApiRpcFetchProvider"
        )
        try:
            await self._check_target()
            return await self._call()
        except FetchTargetRefusedError as refusal:
            logger.warning("Refused to fetch %s: %s", redact_url(self._url), refusal)
            raise

    async def _check_target(self) -> None:
        """With an entry guard, refuse the URL as written and, unless a proxy
        resolves its host, the addresses its host resolves to now."""
        if self._entry_guard is None:
            return
        refusal = self._entry_guard.refused_url(self._url)
        if refusal is not None:
            raise FetchTargetRefusedError(refusal)
        uri = parse_uri(self._url)
        if get_proxy(uri) is None:
            await check_resolved(self._entry_guard, uri.host, uri.port)

    async def _call(self):
        args = self._event.config.rpc_arguments
        method = self._event.config.rpc_method_name
        result = None
        # Note: ``args`` (rpc_arguments) may carry credentials - never log it.
        logger.info(
            f"{self.__class__.__name__} fetching from {redact_url(self._url)} with RPC call {method}"
        )
        connect_kwargs = {}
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
            result = await client.call(method, args)
        return result
