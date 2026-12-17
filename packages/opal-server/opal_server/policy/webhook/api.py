from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import SplitResult, urlparse

from fastapi import APIRouter, Depends, Request, status
from fastapi_websocket_pubsub.pub_sub_server import PubSubEndpoint
from opal_common.authentication.authz import require_unscoped_datasource
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.authentication.types import JWTClaims
from opal_common.authentication.verifier import Unauthorized
from opal_common.http_utils import redact_url
from opal_common.logger import logger
from opal_common.schemas.webhook import GitWebhookRequestParams
from opal_server.config import PolicySourceTypes, opal_server_config
from opal_server.policy.webhook.deps import (
    REPEATED_DELIVERY_WINDOW_SECONDS,
    GitChanges,
    extracted_git_changes,
    signed_delivery,
    validate_git_secret_or_throw,
)


def init_git_webhook_router(
    pubsub_endpoint: PubSubEndpoint, authenticator: JWTAuthenticator
):
    async def dummy_affected_repo_urls(request: Request) -> List[str]:
        return []

    async def require_datasource_token(claims: JWTClaims = Depends(authenticator)):
        try:
            require_unscoped_datasource(authenticator, claims)
        except Unauthorized as e:
            logger.error(f"Unauthorized to trigger the policy webhook: {repr(e)}")
            raise

    source_type = opal_server_config.POLICY_SOURCE_TYPE
    if source_type == PolicySourceTypes.Api:
        route_dependency = require_datasource_token
        func_dependency = dummy_affected_repo_urls
    else:
        route_dependency = validate_git_secret_or_throw
        func_dependency = extracted_git_changes

    return get_webhook_router(
        [Depends(route_dependency)],
        Depends(func_dependency),
        source_type,
        pubsub_endpoint.publish,
    )


def is_matching_webhook_url(input_url: str, urls: List[str], names: List[str]) -> bool:
    parsed = urlparse(input_url)
    netloc = parsed.hostname

    if parsed.port:
        netloc = f"{parsed.hostname}:{parsed.port}"

    normalized = SplitResult(
        scheme=parsed.scheme, netloc=netloc, path=parsed.path, query="", fragment=""
    )

    if urls:
        return str(normalized.geturl()) in urls
    else:
        repo_name_from_path = normalized.path.removeprefix("/").removesuffix(".git")
        return repo_name_from_path in names


def get_webhook_router(
    route_dependencies: List[Depends],
    git_changes: Depends,
    source_type: PolicySourceTypes,
    publish: Callable,
    webhook_config: GitWebhookRequestParams = opal_server_config.POLICY_REPO_WEBHOOK_PARAMS,
):
    if webhook_config is None:
        webhook_config = opal_server_config.POLICY_REPO_WEBHOOK_PARAMS
    router = APIRouter()

    async def answer_webhook(
        request: Request, git_changes: GitChanges
    ) -> Tuple[Optional[Dict[str, Any]], bool]:
        """The answer to a webhook, and whether it starts a policy check."""
        # TODO: breaking change: change "repo_url" to "remote_url" in next major
        if source_type == PolicySourceTypes.Git:
            # look at values extracted from request
            urls = git_changes.urls
            branch = git_changes.branch
            names = git_changes.names

            # Enforce branch matching (webhook to config) if turned on via config
            if (
                opal_server_config.POLICY_REPO_WEBHOOK_ENFORCE_BRANCH
                and opal_server_config.POLICY_REPO_MAIN_BRANCH != branch
            ):
                logger.warning(
                    "Git Webhook ignored - POLICY_REPO_WEBHOOK_ENFORCE_BRANCH is enabled, and POLICY_REPO_MAIN_BRANCH is `{tracking}` but received webhook for a different branch ({branch})",
                    tracking=opal_server_config.POLICY_REPO_MAIN_BRANCH,
                    branch=branch,
                )
                return None, False

            # parse event from header
            if webhook_config.event_header_name is not None:
                event = request.headers.get(webhook_config.event_header_name, "ping")
            # parse event from request body
            elif webhook_config.event_request_key is not None:
                payload = await request.json()
                event = payload.get(webhook_config.event_request_key, "ping")
            else:
                logger.error(
                    "Webhook config is missing both event_request_key and event_header_name. Must have at least one."
                )

            policy_repo_url = opal_server_config.POLICY_REPO_URL

            # Check if the URL we are tracking is mentioned in the webhook
            if policy_repo_url and (
                is_matching_webhook_url(policy_repo_url, urls, names)
                or not webhook_config.match_sender_url
            ):
                logger.info(
                    "triggered webhook on repo: {repo}",
                    repo=redact_url(policy_repo_url),
                    hook_event=event,
                )
                answer = {
                    "status": "ok",
                    "event": event,
                    "repo_url": redact_url(policy_repo_url),
                }
                # Check if this it the right event (push)
                return answer, event == webhook_config.push_event_value
            else:
                logger.warning(
                    "Got an unexpected webhook not matching the tracked repo ({repo}) - with these URLS: {urls} and those names: {names}.",
                    repo=redact_url(policy_repo_url),
                    urls=urls,
                    names=names,
                    hook_event=event,
                )

        elif source_type == PolicySourceTypes.Api:
            logger.info("Triggered webhook to check API bundle URL")
            return {
                "status": "ok",
                "event": "webhook_trigger",
                "repo_url": redact_url(opal_server_config.POLICY_BUNDLE_URL),
            }, True

        return {"status": "ignored", "event": event}, False

    @router.post(
        "/webhook",
        status_code=status.HTTP_200_OK,
        dependencies=route_dependencies,
    )
    async def trigger_webhook(request: Request, git_changes: GitChanges = git_changes):
        # A signed body this worker accepted in the window gets its first answer
        # and starts no check. It is remembered before the publish awaits, so a
        # copy that arrives meanwhile starts none either, and forgotten when the
        # publish fails, so that a redelivery starts one.
        delivery = signed_delivery(request)
        first = delivery.first_answer() if delivery is not None else None
        if first is not None:
            logger.info(
                "Answered a repeated webhook delivery as before, without a new "
                "policy check: this worker accepted the same signed body in the "
                "last {minutes} minutes",
                minutes=REPEATED_DELIVERY_WINDOW_SECONDS // 60,
            )
            return first.answer
        answer, starts_check = await answer_webhook(request, git_changes)
        if delivery is not None:
            delivery.remember(answer)
        if starts_check:
            try:
                # notifies the webhook listener via the pubsub broadcaster
                await publish(opal_server_config.POLICY_REPO_WEBHOOK_TOPIC)
            except BaseException:
                if delivery is not None:
                    delivery.forget()
                raise
        return answer

    return router
