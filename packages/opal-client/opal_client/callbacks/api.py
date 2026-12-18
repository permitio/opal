from typing import List

from fastapi import APIRouter, Depends, HTTPException, Response, status
from opal_client.callbacks.register import CallbacksRegister
from opal_client.config import opal_client_config
from opal_common.authentication.authz import require_peer_type
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.authentication.types import JWTClaims
from opal_common.authentication.verifier import Unauthorized
from opal_common.http_utils import redact_url
from opal_common.logger import logger
from opal_common.schemas.data import CallbackEntry
from opal_common.schemas.security import PeerType
from starlette.status import HTTP_500_INTERNAL_SERVER_ERROR

MASKED_HEADER_VALUE = "***"


def _default_config_has_credential_headers() -> bool:
    """Whether DEFAULT_UPDATE_CALLBACK_CONFIG has a header besides Content-
    Type."""
    default_config = opal_client_config.DEFAULT_UPDATE_CALLBACK_CONFIG
    if isinstance(default_config, dict):
        headers = default_config.get("headers") or {}
    else:
        headers = getattr(default_config, "headers", None) or {}
    return any(name.lower() != "content-type" for name in headers)


def _for_response(entry: CallbackEntry) -> CallbackEntry:
    """The callback as the API returns it: with OPAL_EXCLUDE_POLICY_STORE_SECRETS
    on, its URL's credentials (userinfo, token-like query values), its header
    values and its body are masked (the register keeps them)."""
    if not opal_client_config.EXCLUDE_POLICY_STORE_SECRETS:
        return entry
    masked_config = entry.config
    if masked_config is not None:
        update = {}
        if masked_config.headers:
            update["headers"] = {
                name: MASKED_HEADER_VALUE for name in masked_config.headers
            }
        if masked_config.data is not None:
            update["data"] = MASKED_HEADER_VALUE
        masked_config = masked_config.model_copy(update=update)
    return entry.model_copy(
        update={"url": redact_url(entry.url), "config": masked_config}
    )


def init_callbacks_api(authenticator: JWTAuthenticator, register: CallbacksRegister):
    async def require_listener_token(claims: JWTClaims = Depends(authenticator)):
        try:
            require_peer_type(
                authenticator, claims, PeerType.listener
            )  # may throw Unauthorized
        except Unauthorized as e:
            logger.error(f"Unauthorized to publish update: {repr(e)}")
            raise

    # all the methods in this router requires a valid JWT token with peer_type == listener
    router = APIRouter(
        prefix="/callbacks", dependencies=[Depends(require_listener_token)]
    )

    @router.get("", response_model=List[CallbackEntry])
    async def list_callbacks():
        """List all the callbacks currently registered by OPAL client."""
        return [_for_response(entry) for entry in register.all()]

    @router.get("/{key}", response_model=CallbackEntry)
    async def get_callback_by_key(key: str):
        """Get a callback by its key (if such callback is indeed
        registered)."""
        callback = register.get(key)
        if callback is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="no callback found with this key",
            )
        return _for_response(callback)

    @router.post("", response_model=CallbackEntry)
    async def register_callback(entry: CallbackEntry):
        """Register a new callback by OPAL client, to be called on OPA state
        updates."""
        if (
            entry.config is None
            and not authenticator.enabled
            and not opal_client_config.CALLBACKS_DEFAULT_CONFIG_WITHOUT_KEY
            and _default_config_has_credential_headers()
        ):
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
    async def get_callback_by_key(key: str):
        """Unregisters a callback identified by its key (if such callback is
        indeed registered)."""
        callback = register.get(key)
        if callback is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="no callback found with this key",
            )
        register.remove(key)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    return router
