from typing import TYPE_CHECKING, Any, TypedDict

from fastapi import Response
from fastapi.encoders import jsonable_encoder
from opal_client.config import opal_client_config
from opal_common.schemas.store import JSONPatchAction

if TYPE_CHECKING:
    from ssl import SSLContext

    import aiohttp


class SslContextKwargs(TypedDict, total=False):
    """The ``ssl`` argument of an aiohttp request, set only when a custom SSL context is."""

    ssl: SSLContext


async def proxy_response(response: aiohttp.ClientResponse) -> Response:
    """Returns an aiohttp response's body, status and headers as a FastAPI JSON response."""
    content = await response.text()
    return Response(
        content=content,
        status_code=response.status,
        headers=dict(response.headers),
        media_type="application/json",
    )


def exclude_none_fields(data: object) -> object:
    """Returns the data as a JSON-serializable value with its None values left out."""
    # remove default values from the pydatic model with a None value and also
    # convert the model to a valid JSON serializable type using jsonable_encoder
    return _encoded(data, exclude_none=True)


def _encoded(data: object, *, exclude_none: bool = False) -> Any:  # noqa: ANN401  # any JSON
    # by default jsonable_encoder leaves out the keys that start with _sa, as SQLAlchemy's do
    return jsonable_encoder(data, exclude_none=exclude_none, sqlalchemy_safe=False)


def _patch_action_json(action: JSONPatchAction) -> dict[str, Any]:
    # the action's unset fields (from) are left out, its value kept whole
    encoded = _encoded(action, exclude_none=True)
    if action.value is not None:
        encoded["value"] = _encoded(action.value)
    return encoded


def policy_store_json(data: object) -> object:
    """Data as the client writes it to the policy store.

    The data is a document, or a list of JSON-patch actions. By default
    every null is dropped, nested ones too, as OPAL always did; with
    OPAL_POLICY_STORE_KEEP_NULLS the data is kept as the source sent it
    (a patch action's unset fields are left out either way).
    """
    if not opal_client_config.POLICY_STORE_KEEP_NULLS:
        return exclude_none_fields(data)
    if isinstance(data, list) and data and all(isinstance(item, JSONPatchAction) for item in data):
        return [_patch_action_json(action) for action in data]
    return _encoded(data)
