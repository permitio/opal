from typing import Optional

from fastapi import APIRouter, HTTPException, status
from opal_client.policy.updater import PolicyUpdater
from opal_common.logger import logger


def init_policy_router(policy_updater: Optional[PolicyUpdater]):
    router = APIRouter()

    @router.post("/policy-updater/trigger", status_code=status.HTTP_200_OK)
    async def trigger_policy_update():
        logger.info("triggered policy update from api")
        if policy_updater:
            await policy_updater.trigger_update_policy(force_full_update=True)
            return {"status": "ok"}
        else:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Policy Updater is currently disabled. Policy updates are not available.",
            )

    return router
