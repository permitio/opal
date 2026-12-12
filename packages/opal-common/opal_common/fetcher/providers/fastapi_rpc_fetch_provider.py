"""Simple HTTP get data fetcher using requests supports."""

from typing import ClassVar, Set

from fastapi_websocket_rpc.rpc_methods import RpcMethodsBase
from fastapi_websocket_rpc.websocket_rpc_client import WebSocketRpcClient
from opal_common.fetcher.events import FetcherConfig, FetchEvent
from opal_common.fetcher.fetch_provider import BaseFetchProvider
from opal_common.fetcher.logger import get_logger
from opal_common.http_utils import redact_url

logger = get_logger("rpc_fetch_provider")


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
        args = self._event.config.rpc_arguments
        method = self._event.config.rpc_method_name
        result = None
        # Note: ``args`` (rpc_arguments) may carry credentials - never log it.
        logger.info(
            f"{self.__class__.__name__} fetching from {redact_url(self._url)} with RPC call {method}"
        )
        async with WebSocketRpcClient(
            self._url,
            # we don't expose anything to the server
            RpcMethodsBase(),
            default_response_timeout=4,
            # one connection attempt per fetch attempt: the event's retry
            # config (see BaseFetchProvider.fetch) bounds the attempts
            retry_config=False,
        ) as client:
            result = await client.call(method, args)
        return result
