from typing import Any, override

from fastapi_websocket_pubsub.rpc_event_methods import RpcEventClientMethods
from opal_common.logger import logger


class TenantAwareRpcEventClientMethods(RpcEventClientMethods):
    """Use this methods class when the server uses `TenantAwareRpcEventServerMethods`."""

    TOPIC_SEPARATOR = "::"

    @override
    async def notify(self, subscription: dict[str, Any] | None = None, data: object = None) -> None:
        """Triggers the subscription's topic, without the app id prefix, with the event's data.

        Args:
            subscription: the server's subscription the event matched; its ``topic`` is read.
            data: the event's data.

        Raises:
            TypeError: if no subscription is given.
        """
        if subscription is None:
            msg = "notify needs the subscription the event matched"
            raise TypeError(msg)
        topic = subscription["topic"]
        # Log the topic only: ``data`` is the raw update, fetcher auth headers included.
        logger.info("Received notification of event: {topic}", topic=topic)
        if self.TOPIC_SEPARATOR in topic:
            topic_parts = topic.split(self.TOPIC_SEPARATOR)
            if len(topic_parts) > 1:
                topic = topic_parts[1]  # index 0 holds the app id
        await self.client.trigger_topic(topic=topic, data=data)
