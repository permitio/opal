"""How the client connects to the OPAL server's pub/sub endpoint."""

from typing import Optional

from opal_client.logger import logger
from opal_common.http_utils import redact_url
from tenacity import RetryCallState, retry_if_exception, wait_random_exponential

HANDSHAKE_REFUSED_STATUSES = (401, 403)


def handshake_refused_status(error: BaseException) -> Optional[int]:
    """The HTTP status of a refused websocket handshake (401 or 403), or None.

    websockets >= 14 raises ``InvalidStatus`` with the status on its
    ``response``; older websockets and websocket-client carry
    ``status_code`` on the error itself.
    """
    response = getattr(error, "response", error)
    status = getattr(response, "status_code", None)
    return status if status in HANDSHAKE_REFUSED_STATUSES else None


def _retry_on_errors_only(error: BaseException) -> bool:
    # cancellation and interpreter exits end the retries
    return isinstance(error, Exception)


def pubsub_retry_config(server_url: str) -> dict:
    """Tenacity arguments for the connection attempts of a pub/sub client.

    Every failed attempt, a refused handshake (401/403) included, is retried
    with exponential backoff and full jitter (attempt n waits a random time
    of up to 2**(n-1) seconds, 120 at most), as the RPC library does by
    default for other failures. Its default does not retry a refused
    handshake, and the pub/sub client then reconnects at once, in a loop.
    Each refusal is logged once, at WARNING, with the next wait.

    Args:
        server_url: the pub/sub URL, named in the log (credentials masked).

    Returns:
        The ``retry_config`` to give ``PubSubClient``.
    """

    def log_refusal(retry_state: RetryCallState) -> None:
        status = handshake_refused_status(retry_state.outcome.exception())
        if status is None:
            return
        logger.warning(
            "The server refused the pub/sub connection to {url} (HTTP {status}); "
            "retrying in {wait:.1f}s. Check that OPAL_CLIENT_TOKEN is valid for "
            "this server: not expired, not revoked, signed with the server's key.",
            url=redact_url(server_url),
            status=status,
            wait=retry_state.next_action.sleep,
        )

    return {
        "wait": wait_random_exponential(min=0.1, max=120),
        "retry": retry_if_exception(_retry_on_errors_only),
        "before_sleep": log_refusal,
        "reraise": True,
    }
