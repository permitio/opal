from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, status
from opal_common.authentication.authz import (
    require_peer_type,
    restrict_optional_topics_to_publish,
)
from opal_common.authentication.deps import JWTAuthenticator, get_token_from_header
from opal_common.authentication.types import JWTClaims
from opal_common.authentication.verifier import Unauthorized
from opal_common.http_utils import redact_url
from opal_common.logger import logger
from opal_common.schemas.data import (
    DataSourceConfig,
    DataUpdate,
    DataUpdateReport,
    ServerDataSourceConfig,
)
from opal_common.schemas.security import PeerType
from opal_server.config import opal_server_config
from opal_server.data.data_update_publisher import DataUpdatePublisher
from opal_server.data.external_source import external_source_answer
from opal_server.pubsub import foreign_topics_for_log


def _report_for_log(report: DataUpdateReport) -> Dict[str, Any]:
    """Render a client's update report for logging.

    Drops each entry's ``config`` (fetcher auth headers) and ``data``
    (inline payload), passes each entry's ``url`` through ``redact_url``,
    and names only the keys of the report's ``user_data`` (as
    ``user_data_keys``): a client puts what it likes there.
    """
    rendered = report.model_dump(
        exclude={
            "reports": {"__all__": {"entry": {"config", "data"}}},
            "user_data": True,
        }
    )
    for entry_report in rendered["reports"]:
        entry = entry_report["entry"]
        entry["url"] = redact_url(entry["url"])
    rendered["user_data_keys"] = sorted(report.user_data)
    return rendered


def _restrict_topics_to_allowed_scopes(
    authenticator: JWTAuthenticator, claims: JWTClaims, update: DataUpdate
) -> None:
    """Hold a token with an ``allowed_scopes`` claim to its scopes' topics.

    With authentication on, such a token's update is published only when
    every topic of every entry is a topic of a scope the claim lists
    (``<scope_id>:data:...`` or ``<scope_id>:policy:...``), as ``/ws`` holds
    the token and ``POST /scopes/{scope_id}/data/update`` holds it to the
    scope it names. A token without the claim is not limited here.

    Raises:
        HTTPException: 403, before anything is published, when the claim is
            not a list or a topic is not one of the token's scopes' topics.
    """
    if not authenticator.enabled or "allowed_scopes" not in claims:
        return
    allowed_scopes = claims["allowed_scopes"]
    if not isinstance(allowed_scopes, list):
        logger.warning(
            "Refused a data update: the token's allowed_scopes claim is not a "
            "list: {allowed_scopes!r}",
            allowed_scopes=allowed_scopes,
        )
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail="The token's 'allowed_scopes' claim is not a list",
        )
    topics = [topic for entry in update.entries for topic in entry.topics]
    foreign_topics = foreign_topics_for_log(topics, allowed_scopes)
    if foreign_topics is None:
        return
    logger.warning(
        "Refused a data update on topics {topics}: a token with allowed_scopes "
        "{allowed_scopes!r} may publish only on its own scopes' topics",
        topics=foreign_topics,
        allowed_scopes=allowed_scopes,
    )
    raise HTTPException(
        status.HTTP_403_FORBIDDEN,
        detail=(
            "This token may publish only on its own scopes' topics, not on "
            f"{foreign_topics}: publish a scope's data update with "
            "POST /scopes/{scope_id}/data/update"
        ),
    )


def init_data_updates_router(
    data_update_publisher: DataUpdatePublisher,
    data_sources_config: ServerDataSourceConfig,
    authenticator: JWTAuthenticator,
):
    router = APIRouter()

    @router.get(opal_server_config.ALL_DATA_ROUTE)
    async def default_all_data():
        """A fake data source configured to be fetched by the default data
        source config.

        If the user deploying OPAL did not set DATA_CONFIG_SOURCES
        properly, OPAL clients will be hitting this route, which will
        return an empty dataset (empty dict).
        """
        logger.warning(
            "Serving default all-data route, meaning DATA_CONFIG_SOURCES was not configured!"
        )
        return {}

    @router.post(
        opal_server_config.DATA_CALLBACK_DEFAULT_ROUTE,
        dependencies=[Depends(authenticator)],
    )
    async def log_client_update_report(report: DataUpdateReport):
        """A data update callback to be called by the OPAL client after
        completing an update.

        If the user deploying OPAL-client did not set
        OPAL_DEFAULT_UPDATE_CALLBACKS properly, this method will be
        called as the default callback (will simply log the report).
        """
        logger.info("Received update report: {report}", report=_report_for_log(report))
        return {}  # simply returns 200

    @router.get(
        opal_server_config.DATA_CONFIG_ROUTE,
        response_model=DataSourceConfig,
        responses={
            307: {
                "description": (
                    "Only with OPAL_DATA_CONFIG_EXTERNAL_SOURCE_FETCH=false: the data "
                    "source configuration is at an external source, and the caller is "
                    "redirected there"
                )
            },
            502: {
                "description": (
                    "The data source configuration is at an external source, and the "
                    "server could not get it: the source failed, or its answer is "
                    "larger than OPAL_HTTP_FETCHER_MAX_RESPONSE_BYTES"
                )
            },
        },
    )
    async def get_data_sources_config(
        authorization: Optional[str] = Header(None),
        claims: JWTClaims = Depends(authenticator),
    ):
        """Provides OPAL clients with their base data config, meaning from
        where they should fetch a *complete* picture of the policy data they
        need.

        Clients will use this config to pull all data when they
        initially load and when they are reconnected to server after a
        period of disconnection (in which they cannot receive
        incremental updates).

        This is the server-wide config, fetcher headers included. A token
        with an ``allowed_scopes`` claim is held to its scopes, so it is
        refused (403): a scoped client gets its data config from
        ``GET /scopes/{scope_id}/data``. A listener token is for calling an
        opal-client's own API, and is refused too, as ``/ws`` refuses it.
        With authentication off the claims are empty, and nothing is
        refused.
        """
        if claims.get("peer_type") == PeerType.listener:
            logger.warning(
                "Refused GET {route} to a listener token: a listener token is for "
                "an opal-client's own API; use a client or datasource token",
                route=opal_server_config.DATA_CONFIG_ROUTE,
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    "A listener token may not get the server-wide data config: use "
                    "a client or datasource token"
                ),
            )
        if "allowed_scopes" in claims:
            logger.warning(
                "Refused GET {route} to a token with allowed_scopes {allowed_scopes!r}: "
                "it serves the server-wide data config",
                route=opal_server_config.DATA_CONFIG_ROUTE,
                allowed_scopes=claims["allowed_scopes"],
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    "A token with an 'allowed_scopes' claim may not get the "
                    "server-wide data config: get a scope's data config with "
                    "GET /scopes/{scope_id}/data"
                ),
            )
        if data_sources_config.config is not None:
            logger.info("Serving source configuration")
            return data_sources_config.config
        elif data_sources_config.external_source_url is not None:
            # The external source gets the client's token: in the redirect's
            # URL, or in a header when the server fetches the config itself.
            # With authentication on, the authenticator has already refused a
            # request without one; with it off, the client may send none.
            return await external_source_answer(
                str(data_sources_config.external_source_url),
                get_token_from_header(authorization),
            )
        else:
            logger.error(
                "data source configuration is invalid: neither an inline config "
                "nor an external_source_url was provided"
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Did not find a data source configuration!",
            )

    @router.post(opal_server_config.DATA_CONFIG_ROUTE)
    async def publish_data_update_event(
        update: DataUpdate, claims: JWTClaims = Depends(authenticator)
    ):
        """Provides data providers (i.e: one of the backend services owned by
        whomever deployed OPAL) with the ability to push incremental policy
        data updates to OPAL clients.

        Each update contains instructions on:
        - how to fetch the data
        - where should OPAL client store the data in OPA document hierarchy
        - what clients should receive the update (through topics, only clients subscribed to provided topics will be notified)

        Answers ``{"status": "ok"}``, or ``{"status": "ok", "delivered": false}``
        while a broadcaster backbone gap freezes publishes
        (OPAL_BROADCAST_FREEZE_ON_DISCONNECT): no client got the update.
        """
        try:
            require_peer_type(
                authenticator, claims, PeerType.datasource
            )  # may throw Unauthorized
            restrict_optional_topics_to_publish(
                authenticator, claims, update
            )  # may throw Unauthorized
        except Unauthorized as e:
            logger.error(f"Unauthorized to publish update: {repr(e)}")
            raise
        _restrict_topics_to_allowed_scopes(authenticator, claims, update)

        frozen = data_update_publisher.would_freeze(update)
        await data_update_publisher.publish_data_updates(update)
        if frozen:
            return {"status": "ok", "delivered": False}
        return {"status": "ok"}

    return router
