from typing import TYPE_CHECKING, Annotated, Any
from urllib.parse import SplitResult, urlparse

from fastapi import APIRouter, Depends, HTTPException, Request, status
from opal_common.authentication.authz import require_unscoped_datasource
from opal_common.authentication.types import JWTClaims  # noqa: TC002  # FastAPI reads it at runtime
from opal_common.authentication.verifier import Unauthorized
from opal_common.http_utils import redact_url
from opal_common.logger import logger
from opal_server.config import PolicySourceTypes, opal_server_config
from opal_server.policy.watcher.manifest import get_active_policy_bundle_sources
from opal_server.policy.watcher.task import policy_webhook_topic
from opal_server.policy.webhook.deps import (
    REPEATED_DELIVERY_WINDOW_SECONDS,
    GitChanges,
    extracted_git_changes,
    signed_delivery,
    validate_git_secret_or_throw,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from fastapi import params
    from fastapi_websocket_pubsub.pub_sub_server import PubSubEndpoint
    from opal_common.authentication.deps import JWTAuthenticator
    from opal_common.schemas.webhook import GitWebhookRequestParams


def init_git_webhook_router(
    pubsub_endpoint: PubSubEndpoint, authenticator: JWTAuthenticator
) -> APIRouter:
    """Create the router of POST /webhook for the server's policy source type.

    With an API policy source the route takes a datasource token; with a git
    one, a webhook that the git service signed or sent with the secret.

    Args:
        pubsub_endpoint: Publishes the webhook topic, which starts a policy check.
        authenticator: Checks the datasource token, with an API policy source.

    Returns:
        The router.
    """

    async def dummy_affected_repo_urls(_request: Request) -> list[str]:
        return []

    async def require_datasource_token(
        claims: Annotated[JWTClaims, Depends(authenticator)],
    ) -> None:
        try:
            require_unscoped_datasource(authenticator, claims)
        except Unauthorized as e:
            logger.error(  # noqa: TRY400  # no traceback per refused request
                "Unauthorized to trigger the policy webhook: {!r}", e
            )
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


def is_matching_webhook_url(input_url: str, urls: list[str], names: list[str]) -> bool:
    """Whether a webhook's repo URL is one of ``urls``, or its path one of ``names``.

    Args:
        input_url: The tracked repo's URL.
        urls: The repo URLs the webhook names.
        names: The repo full names the webhook names.

    Returns:
        Whether the webhook is about the tracked repo.
    """
    parsed = urlparse(input_url)
    netloc = "" if parsed.hostname is None else parsed.hostname

    if parsed.port is not None and parsed.port != 0:
        netloc = f"{parsed.hostname}:{parsed.port}"

    normalized = SplitResult(
        scheme=parsed.scheme, netloc=netloc, path=parsed.path, query="", fragment=""
    )

    if urls:
        return str(normalized.geturl()) in urls
    repo_name_from_path = normalized.path.removeprefix("/").removesuffix(".git")
    return repo_name_from_path in names


async def _webhook_event(request: Request, webhook_config: GitWebhookRequestParams) -> object:
    """Return the git webhook's event, from its header or its body.

    Raises:
        RuntimeError: the webhook config names neither the event's header nor its key.
    """
    # parse event from header
    if webhook_config.event_header_name is not None:
        return request.headers.get(webhook_config.event_header_name, "ping")
    # parse event from request body
    if webhook_config.event_request_key is not None:
        payload = await request.json()
        return payload.get(webhook_config.event_request_key, "ping")
    logger.error(
        "Webhook config is missing both event_request_key and event_header_name. "
        "Must have at least one."
    )
    msg = "The webhook config has neither event_header_name nor event_request_key"
    raise RuntimeError(msg)


async def _answer_git_webhook(
    request: Request, git_changes: GitChanges, webhook_config: GitWebhookRequestParams
) -> tuple[dict[str, Any] | None, bool]:
    """Return the answer to a git webhook, and whether it starts a policy check."""
    # A breaking change for the next major version: "repo_url" becomes "remote_url".
    # look at values extracted from request
    urls = git_changes.urls
    branch = git_changes.branch
    names = git_changes.names

    # Enforce branch matching (webhook to config) if turned on via config
    if (
        opal_server_config.POLICY_REPO_WEBHOOK_ENFORCE_BRANCH
        and branch != opal_server_config.POLICY_REPO_MAIN_BRANCH
    ):
        logger.warning(
            "Git Webhook ignored - POLICY_REPO_WEBHOOK_ENFORCE_BRANCH is enabled, and "
            "POLICY_REPO_MAIN_BRANCH is `{tracking}` but received webhook for a different "
            "branch ({branch})",
            tracking=opal_server_config.POLICY_REPO_MAIN_BRANCH,
            branch=branch,
        )
        return None, False

    event = await _webhook_event(request, webhook_config)

    policy_repo_url = opal_server_config.POLICY_REPO_URL

    # Check if the URL we are tracking is mentioned in the webhook
    if (
        policy_repo_url is not None
        and policy_repo_url != ""
        and (
            is_matching_webhook_url(policy_repo_url, urls, names)
            or not webhook_config.match_sender_url
        )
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
    logger.warning(
        "Got an unexpected webhook not matching the tracked repo ({repo}) - with these "
        "URLS: {urls} and those names: {names}.",
        repo=None if policy_repo_url is None else redact_url(policy_repo_url),
        urls=urls,
        names=names,
        hook_event=event,
    )
    return {"status": "ignored", "event": event}, False


async def _answer_webhook(
    request: Request,
    git_changes: GitChanges,
    source_type: PolicySourceTypes,
    webhook_config: GitWebhookRequestParams,
) -> tuple[dict[str, Any] | None, bool, str, object | None]:
    """Return a webhook answer, its publish target, and whether it starts a check."""
    if source_type == PolicySourceTypes.Git:
        answer, starts_check = await _answer_git_webhook(request, git_changes, webhook_config)
        return answer, starts_check, opal_server_config.POLICY_REPO_WEBHOOK_TOPIC, None

    try:
        sources = (await get_active_policy_bundle_sources()).sources
    except Exception as exc:
        logger.warning(
            "Policy bundle source registry is unavailable (error type: {error_type})",
            error_type=type(exc).__name__,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="policy source registry is not ready",
        ) from exc

    source_id = request.query_params.get("source_id")
    if sources or opal_server_config.POLICY_BUNDLE_MANIFEST_URL:
        if source_id is None and len(sources) == 1:
            source_id = sources[0].source_id
        if source_id is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="source_id is required when multiple API bundle sources are configured",
            )
        source = next((item for item in sources if item.source_id == source_id), None)
        if source is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"unknown API bundle source: {source_id}",
            )
        bundle_url = source.url
        topic = (
            opal_server_config.POLICY_REPO_WEBHOOK_TOPIC
            if opal_server_config.POLICY_BUNDLE_MANIFEST_URL
            else policy_webhook_topic(source_id)
        )
    else:
        if source_id is not None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"unknown API bundle source: {source_id}",
            )
        bundle_url = opal_server_config.POLICY_BUNDLE_URL
        topic = opal_server_config.POLICY_REPO_WEBHOOK_TOPIC

    answer = {
        "status": "ok",
        "event": "webhook_trigger",
        "repo_url": None if bundle_url is None else redact_url(bundle_url),
        "source_id": source_id,
    }
    data = {"source_id": source_id} if opal_server_config.POLICY_BUNDLE_MANIFEST_URL else None
    return answer, True, topic, data


def get_webhook_router(
    route_dependencies: Sequence[params.Depends],
    git_changes: params.Depends,
    source_type: PolicySourceTypes,
    publish: Callable[..., Awaitable[object]],
    webhook_config: GitWebhookRequestParams | None = opal_server_config.POLICY_REPO_WEBHOOK_PARAMS,
) -> APIRouter:
    """Create the router of POST /webhook, which starts a policy check.

    A signed body the worker accepted in the last
    ``REPEATED_DELIVERY_WINDOW_SECONDS`` gets its first answer and starts no
    check.

    Args:
        route_dependencies: Check the webhook's secret or token.
        git_changes: The dependency that reads what the webhook says changed.
        source_type: The policy source type (git or API).
        publish: Publishes the webhook topic, which starts a policy check.
        webhook_config: How to read the webhook; None for
            ``OPAL_POLICY_REPO_WEBHOOK_PARAMS``.

    Returns:
        The router.
    """
    if webhook_config is None:
        webhook_config = opal_server_config.POLICY_REPO_WEBHOOK_PARAMS
    config = webhook_config
    router = APIRouter()

    @router.post(
        "/webhook",
        status_code=status.HTTP_200_OK,
        dependencies=route_dependencies,
        response_model=None,
    )
    async def trigger_webhook(
        request: Request, changes: Annotated[GitChanges, git_changes]
    ) -> dict[str, Any] | None:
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
        answer, starts_check, topic, data = await _answer_webhook(
            request, changes, source_type, config
        )
        if delivery is not None:
            delivery.remember(answer)
        if starts_check:
            try:
                # notifies the webhook listener via the pubsub broadcaster
                if data is None:
                    await publish(topic)
                else:
                    await publish(topic, data=data)
            except BaseException:
                if delivery is not None:
                    delivery.forget()
                raise
        return answer

    return router
