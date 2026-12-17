from typing import TYPE_CHECKING

from fastapi import APIRouter, HTTPException, status
from opal_common.logger import logger

if TYPE_CHECKING:
    from opal_client.data.updater import DataUpdater


def init_data_router(data_updater: DataUpdater | None) -> APIRouter:
    """Returns the router of the route that makes the data updater refetch the base data.

    Args:
        data_updater: the client's data updater, or None when data updates are disabled.
    """
    router = APIRouter()

    @router.post("/data-updater/trigger", status_code=status.HTTP_200_OK, response_model=None)
    async def trigger_policy_data_update() -> dict[str, str]:
        logger.info("triggered policy data update from api")
        if data_updater:
            await data_updater.get_base_policy_data(data_fetch_reason="request from sdk")
            return {"status": "ok"}
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Data Updater is currently disabled. Dynamic data updates are not available.",
        )

    return router
