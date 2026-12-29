from typing import TYPE_CHECKING

from fastapi import APIRouter, HTTPException, status
from opal_common.logger import logger

if TYPE_CHECKING:
    from opal_client.policy.updater import PolicyUpdater


def init_policy_router(policy_updater: PolicyUpdater | None) -> APIRouter:
    """Returns the router of the route that makes the policy updater refetch the full policy.

    Args:
        policy_updater: the client's policy updater, or None when policy updates are disabled.
    """
    router = APIRouter()

    @router.post("/policy-updater/trigger", status_code=status.HTTP_200_OK, response_model=None)
    async def trigger_policy_update() -> dict[str, str]:
        logger.info("triggered policy update from api")
        if policy_updater:
            await policy_updater.trigger_update_policy(force_full_update=True)
            return {"status": "ok"}
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Policy Updater is currently disabled. Policy updates are not available.",
        )

    return router
