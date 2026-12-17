from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, status
from opal_client.config import opal_client_config
from opal_common.authentication.authz import require_peer_type
from opal_common.authentication.types import JWTClaims  # noqa: TC002  # FastAPI reads it
from opal_common.authentication.verifier import Unauthorized
from opal_common.http_utils import redact_url
from opal_common.logger import logger
from opal_common.schemas.data import CallbackEntry
from opal_common.schemas.security import PeerType
from starlette.status import HTTP_500_INTERNAL_SERVER_ERROR

if TYPE_CHECKING:
    from opal_client.callbacks.register import CallbacksRegister
    from opal_common.authentication.deps import JWTAuthenticator

MASKED_HEADER_VALUE = "***"


def _default_config_has_credential_headers() -> bool:
    """Whether DEFAULT_UPDATE_CALLBACK_CONFIG has a header besides Content-Type."""
    default_config = opal_client_config.DEFAULT_UPDATE_CALLBACK_CONFIG
    if isinstance(default_config, dict):
        headers = default_config.get("headers") or {}
    else:
        headers = getattr(default_config, "headers", None) or {}
    return any(name.lower() != "content-type" for name in headers)


def _for_response(entry: CallbackEntry) -> CallbackEntry:
    """The callback as the API returns it.

    With OPAL_EXCLUDE_POLICY_STORE_SECRETS on, its URL's credentials
    (userinfo, token-like query values), its header values and its body are
    masked (the register keeps them).
    """
    if not opal_client_config.EXCLUDE_POLICY_STORE_SECRETS:
        return entry
    masked_config = entry.config
    if masked_config is not None:
        update: dict[str, object] = {}
        headers = masked_config.headers
        if headers is not None and headers:
            update["headers"] = dict.fromkeys(headers, MASKED_HEADER_VALUE)
        if masked_config.data is not None:
            update["data"] = MASKED_HEADER_VALUE
        masked_config = masked_config.model_copy(update=update)
    return entry.model_copy(update={"url": redact_url(entry.url), "config": masked_config})


def _refuses_default_config(entry: CallbackEntry, authenticator: JWTAuthenticator) -> bool:
    """Whether a callback without a config of its own must be refused.

    It would get the headers of DEFAULT_UPDATE_CALLBACK_CONFIG while the
    client's API takes no token.
    """
    return (
        entry.config is None
        and not authenticator.enabled
        and not opal_client_config.CALLBACKS_DEFAULT_CONFIG_WITHOUT_KEY
        and _default_config_has_credential_headers()
    )


def _registered_callback(register: CallbacksRegister, key: str) -> CallbackEntry:
    """The callback registered under the key.

    Raises:
        HTTPException: 404 when no callback is registered under the key.
    """
    callback = register.get(key)
    if callback is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="no callback found with this key",
        )
    return callback


def init_callbacks_api(authenticator: JWTAuthenticator, register: CallbacksRegister) -> APIRouter:
    """Returns the router of the client's callbacks API.

    Args:
        authenticator: checks the JWT every route of the router requires
            (peer type listener).
        register: the callbacks the client calls after a data update.
    """

    async def require_listener_token(claims: Annotated[JWTClaims, Depends(authenticator)]) -> None:
        try:
            require_peer_type(authenticator, claims, PeerType.listener)  # may throw Unauthorized
        except Unauthorized as e:
            logger.error(  # noqa: TRY400  # a refused caller, logged without a traceback
                "Unauthorized to publish update: {}", repr(e)
            )
            raise

    # all the methods in this router requires a valid JWT token with peer_type == listener
    router = APIRouter(prefix="/callbacks", dependencies=[Depends(require_listener_token)])

    @router.get("", response_model=list[CallbackEntry])
    async def list_callbacks() -> list[CallbackEntry]:
        """List all the callbacks currently registered by OPAL client."""
        return [_for_response(entry) for entry in register.all()]

    @router.get("/{key}", response_model=CallbackEntry)
    async def get_callback_by_key(key: str) -> CallbackEntry:
        """Get a callback by its key (if such callback is indeed registered)."""
        return _for_response(_registered_callback(register, key))

    @router.post("", response_model=CallbackEntry)
    async def register_callback(entry: CallbackEntry) -> CallbackEntry:
        """Register a new callback by OPAL client, to be called on OPA state updates."""
        if _refuses_default_config(entry, authenticator):
            logger.warning(
                "Refused to register callback {url}: without OPAL_AUTH_PUBLIC_KEY a "
                "callback without its own config does not get the headers of "
                "DEFAULT_UPDATE_CALLBACK_CONFIG",
                url=redact_url(entry.url),
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="A callback without a config of its own would get the headers "
                "of DEFAULT_UPDATE_CALLBACK_CONFIG, and this client's API takes no "
                "token (OPAL_AUTH_PUBLIC_KEY is not set). Give the callback its own "
                "config, set OPAL_AUTH_PUBLIC_KEY, or set "
                "OPAL_CALLBACKS_DEFAULT_CONFIG_WITHOUT_KEY=true.",
            )
        saved_key = register.put(url=entry.url, config=entry.config, key=entry.key)
        saved_entry = register.get(saved_key)
        if saved_entry is None:
            raise HTTPException(
                status_code=HTTP_500_INTERNAL_SERVER_ERROR,
                detail="could not register callback",
            )
        return _for_response(saved_entry)

    @router.delete("/{key}", status_code=status.HTTP_204_NO_CONTENT)
    async def unregister_callback(key: str) -> Response:
        """Unregisters a callback identified by its key (if such callback is indeed registered)."""
        _registered_callback(register, key)
        register.remove(key)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    return router
