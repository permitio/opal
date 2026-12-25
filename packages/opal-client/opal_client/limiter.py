from typing import TYPE_CHECKING, Any

import aiohttp
from fastapi import HTTPException, status
from opal_client.config import opal_client_config
from opal_common.http_utils import env_proxy_options
from opal_common.logger import logger
from opal_common.logging_utils.errors import describe_error
from opal_common.security.sslcontext import get_custom_ssl_context
from opal_common.utils import get_authorization_header, tuple_to_dict
from tenacity import retry, stop, wait_random_exponential

if TYPE_CHECKING:
    from collections.abc import Coroutine

    from opal_client.utils import SslContextKwargs


class StartupLoadLimiter:
    """Validates OPAL server is not too loaded before starting up."""

    def __init__(self, backend_url: str | None = None, token: str | None = None) -> None:
        """Sets the server and token the load-limit pass is asked with.

        Args:
            backend_url: Defaults to opal_client_config.SERVER_URL.
            token: Defaults to opal_client_config.CLIENT_TOKEN.
        """
        self._backend_url = backend_url or opal_client_config.SERVER_URL
        self._loadlimit_endpoint_url = f"{self._backend_url}/loadlimit"

        self._token = token or opal_client_config.CLIENT_TOKEN
        self._auth_headers = tuple_to_dict(get_authorization_header(self._token))
        self._custom_ssl_context = get_custom_ssl_context()
        self._ssl_context_kwargs: SslContextKwargs = (
            {"ssl": self._custom_ssl_context} if self._custom_ssl_context is not None else {}
        )

    @retry(wait=wait_random_exponential(max=10), stop=stop.stop_never, reraise=True)
    async def wait_for_server_ready(self) -> None:
        """Waits, retrying with backoff, until the server's load-limit endpoint returns 200.

        The session has no ``trust_env``, which would also read ``~/.netrc`` for the server's host
        and refuse the request when it has credentials there beside the Authorization header. The
        proxy is taken from the environment, as ``trust_env`` would.
        """
        logger.info("Trying to get server's load limit pass")
        proxy_options = await env_proxy_options(
            self._loadlimit_endpoint_url, {"content-type": "text/plain", **self._auth_headers}
        )
        async with aiohttp.ClientSession() as session:
            try:
                async with session.get(
                    self._loadlimit_endpoint_url,
                    **proxy_options,
                    **self._ssl_context_kwargs,
                ) as response:
                    if response.status != status.HTTP_200_OK:
                        logger.warning("loadlimit endpoint returned status {}", response.status)
                        raise HTTPException(response.status)
            except (aiohttp.ClientError, TimeoutError) as e:
                logger.warning("server connection error: {err}", err=describe_error(e))
                raise

    def __call__(self) -> Coroutine[Any, Any, None]:
        """Returns the wait_for_server_ready coroutine."""
        return self.wait_for_server_ready()
