import asyncio
import json
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import aiohttp
from opal_client.callbacks.register import CallbackConfig, CallbacksRegister
from opal_client.config import opal_client_config
from opal_client.data.fetcher import DataFetcher
from opal_common.fetcher.fetch_targets import EntryFetchGuard
from opal_common.fetcher.providers.http_fetch_provider import HttpFetcherConfig
from opal_common.http_utils import is_http_error_response, redact_url
from opal_common.logger import logger
from opal_common.logging_utils.errors import describe_error
from opal_common.schemas.data import DataUpdateReport

GetUserDataHandler = Callable[[DataUpdateReport], Awaitable[Dict[str, Any]]]

# Each entry's fetcher ``config`` (auth headers) and inline ``data`` stay out of
# the payload sent to callbacks.
_CALLBACK_PAYLOAD_EXCLUDE = {"reports": {"__all__": {"entry": {"config", "data"}}}}


def build_callback_payload(report: DataUpdateReport) -> str:
    """Serializes a report into the JSON body POSTed to callback urls.

    Each entry's ``config`` and ``data`` are omitted rather than nulled, since
    receivers may declare them with non-null defaults (e.g. ``config: dict =
    {}``), and each entry's url is passed through ``redact_url``. Every other
    field - including subclass-only entry fields - is kept, and the result still
    parses as a ``DataUpdateReport``.
    """
    payload = report.model_dump(mode="json", exclude=_CALLBACK_PAYLOAD_EXCLUDE)
    for entry_report in payload["reports"]:
        entry = entry_report["entry"]
        entry["url"] = redact_url(entry["url"])
    # compact and UTF-8, like model_dump_json()
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def _requests(
    callbacks: List[CallbackConfig], report_data: str
) -> List[Tuple[str, HttpFetcherConfig, None]]:
    """A (url, config, None) fetch request for each callback, each with its
    own copy of the config carrying the report: the registered configs are
    shared (GET /callbacks serves them, and DEFAULT_UPDATE_CALLBACK_CONFIG
    backs every url-only callback)."""
    return [
        (url, config.model_copy(update={"data": report_data}), None)
        for url, config in callbacks
    ]


class CallbacksReporter:
    """Sends a report to the callbacks on the callbacks register, and to the
    callbacks a data update message names.

    The operator's callbacks, those on the register and the operator's
    default urls a message names, are sent through a fetcher that checks
    no target. The publisher's, every other callback a message names,
    are sent through one with an entry guard (EntryFetchGuard): its HTTP
    fetch provider refuses what it would refuse for a data source entry,
    the addresses the callback's host resolves to and each redirect
    included.
    """

    def __init__(
        self,
        register: CallbacksRegister,
        data_fetcher: Optional[DataFetcher] = None,
        message_fetcher: Optional[DataFetcher] = None,
    ) -> None:
        """
        Args:
            register: The operator's callbacks.
            data_fetcher: Sends the operator's callbacks.
            message_fetcher: Sends the publisher's callbacks; it needs an
                entry guard. Defaults to a fetcher with one for
                OPAL_POLICY_STORE_URL.
        """
        self._register = register
        self._fetcher = data_fetcher or DataFetcher()
        self._message_fetcher = message_fetcher or DataFetcher(
            entry_guard=EntryFetchGuard(opal_client_config.POLICY_STORE_URL)
        )
        self._get_user_data_handler: Optional[GetUserDataHandler] = None

    async def start(self):
        await self._fetcher.start()
        await self._message_fetcher.start()

    async def stop(self):
        await self._fetcher.stop()
        await self._message_fetcher.stop()

    def set_user_data_handler(self, handler: GetUserDataHandler):
        if self._get_user_data_handler is not None:
            logger.warning("set_user_data_handler called and already have a handler.")
        self._get_user_data_handler = handler

    async def report_update_results(
        self,
        report: DataUpdateReport,
        extra_callbacks: Optional[List[CallbackConfig]] = None,
        operator_callbacks: Optional[List[CallbackConfig]] = None,
    ):
        """Sends ``report`` to the register's callbacks and to those given.

        Args:
            report: The outcome of an update.
            extra_callbacks: The publisher's callbacks a data update message
                names (MessageCallbacks.publishers), sent through the fetcher
                with the entry guard.
            operator_callbacks: The operator's callbacks a data update message
                names (MessageCallbacks.operators), sent as the register's.
        """
        try:
            if self._get_user_data_handler is not None:
                report = report.model_copy()
                report.user_data = await self._get_user_data_handler(report)
            report_data = build_callback_payload(report)

            # the register's configs should not be None
            registered = [
                (entry.url, entry.config or HttpFetcherConfig())
                for entry in self._register.all()
            ]
            operator_requests = _requests(
                registered + (operator_callbacks or []), report_data
            )
            publisher_requests = _requests(extra_callbacks or [], report_data)

            # log only the URLs — FetcherConfig may carry Authorization headers and the full report payload.
            # Callback URLs are user-supplied and can embed credentials, so redact them too.
            urls = [
                redact_url(request[0])
                for request in operator_requests + publisher_requests
            ]
            logger.info("Reporting the update to requested callbacks", urls=urls)
            sends = []
            if operator_requests:
                sends.append(self._fetcher.handle_urls(operator_requests))
            if publisher_requests:
                sends.append(self._message_fetcher.handle_urls(publisher_requests))
            sent = await asyncio.gather(*sends)
            report_results = [result for results in sent for result in results]
            # log reports which we failed to send
            for url, config, result in report_results:
                if isinstance(result, Exception):
                    logger.error(
                        "Failed to send report to {url}, info={exc_info}",
                        url=redact_url(url),
                        exc_info=describe_error(result),
                    )
                if isinstance(
                    result, aiohttp.ClientResponse
                ) and is_http_error_response(result):  # error responses
                    # Not necessarily JSON (e.g. an HTML page from a proxy), and
                    # result.json() would raise ContentTypeError for it.
                    body = await result.text(errors="replace")
                    try:
                        error_content = json.loads(body)
                    except json.JSONDecodeError:
                        error_content = body
                    logger.error(
                        "Failed to send report to {url}, got response code {status} with error: {error}",
                        url=redact_url(url),
                        status=result.status,
                        error=error_content,
                    )
        except Exception:
            logger.exception("Failed to execute report_update_results")
