import hashlib
import hmac
import re
from typing import Any, Dict, List, Optional

from fastapi import Header, HTTPException, Request, status
from opal_common.schemas.webhook import GitWebhookRequestParams, SecretTypeEnum
from opal_server.config import opal_server_config
from pydantic import BaseModel


def validate_git_secret_or_throw_factory(
    webhook_secret: Optional[str] = opal_server_config.POLICY_REPO_WEBHOOK_SECRET,
    webhook_params: GitWebhookRequestParams = opal_server_config.POLICY_REPO_WEBHOOK_PARAMS,
):
    """Factory function to create secret validator dependency according to
    config.

    Returns: validate_git_secret_or_throw (async function)

    Args:
        webhook_secret (Optional[ str ], optional): The secret to validate. Defaults to opal_server_config.POLICY_REPO_WEBHOOK_SECRET.
        webhook_params (GitWebhookRequestParams, optional):The webhook configuration - including how to parse the secret. Defaults to opal_server_config.POLICY_REPO_WEBHOOK_PARAMS.
    """

    async def validate_git_secret_or_throw(request: Request) -> bool:
        """Authenticates a request from a git service webhook system by
        checking that the request contains a valid signature (i.e: via the
        secret stored on github) or a valid token (as stored in Gitlab)."""
        if webhook_secret is None:
            # webhook can be configured without secret (not recommended but quite possible)
            return True

        # get the secret the git service has sent us
        incoming_secret = request.headers.get(webhook_params.secret_header_name, "")

        # parse out the actual secret (Some services like Github add prefixes)
        matches = re.findall(
            webhook_params.secret_parsing_regex,
            incoming_secret,
        )
        incoming_secret = matches[0] if len(matches) > 0 else None

        # check we actually got something
        if incoming_secret is None or len(incoming_secret) == 0:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="No secret was provided!",
            )

        # Check secret as signature
        if webhook_params.secret_type == SecretTypeEnum.signature:
            # calculate our signature on the post body
            payload = await request.body()
            our_signature = hmac.new(
                webhook_secret.encode("utf-8"),
                payload,
                hashlib.sha256,
            ).hexdigest()

            # compare signatures on the post body
            provided_signature = incoming_secret
            if not hmac.compare_digest(
                our_signature.encode("utf-8"), provided_signature.encode("utf-8")
            ):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="signatures didn't match!",
                )
        # Check secret as token
        elif not hmac.compare_digest(
            incoming_secret.encode("utf-8"), webhook_secret.encode("utf-8")
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="secret-tokens didn't match!",
            )

        return True

    return validate_git_secret_or_throw


# Init with defaults
validate_git_secret_or_throw = validate_git_secret_or_throw_factory()


class GitChanges(BaseModel):
    """The summary of a webhook as the properties of what has changed on the
    reporting Git repo.

    urls - the affected repo URLS
    branch - the branch the event affected
    """

    urls: List[str] = []
    branch: Optional[str] = None
    names: List[str] = []


def _object(payload: Dict[str, Any], key: str) -> Dict[str, Any]:
    """``payload[key]`` when it is a JSON object, else an empty one."""
    value = payload.get(key)
    return value if isinstance(value, dict) else {}


def _strings(*values: Any) -> List[str]:
    """The distinct strings among ``values``; anything else is left out."""
    return list({value for value in values if isinstance(value, str)})


async def _json_object(request: Request) -> Dict[str, Any]:
    """The request's body as a JSON object.

    Raises:
        HTTPException: 400, when the body is not JSON or not a JSON object.
    """
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The webhook body is not JSON",
        )
    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The webhook body must be a JSON object",
        )
    return payload


async def extracted_git_changes(request: Request) -> GitChanges:
    """Extracts the repo url from a webhook request payload.

    used to make sure that the webhook was triggered on *our* monitored
    repo.

    This functions search for common patterns for where the affected URL
    may appear in the webhook. A field of another type than the patterns
    expect counts as missing.

    Raises:
        HTTPException: 400, when the body is not a JSON object, or names no
            repo url or full name.
    """
    payload = await _json_object(request)

    ### --- Get branch ---  ###
    # Gitlab / gitHub style
    ref = payload.get("ref", None)

    # Azure style
    if ref is None:
        ref = _object(payload, "refUpdates").get("name", None)

    if isinstance(ref, str):
        # remove prefix
        if ref.startswith("refs/heads/"):
            branch = ref[11:]
        else:
            branch = ref
    else:
        branch = None

    ### Get urls ###

    # Github style
    repo_payload = _object(payload, "repository")
    # Gitlab style
    project_payload = _object(payload, "project")
    # Azure style
    azure_repo_payload = _object(_object(payload, "resource"), "repository")

    urls = _strings(
        azure_repo_payload.get("remoteUrl"),
        repo_payload.get("git_url"),
        repo_payload.get("ssh_url"),
        repo_payload.get("clone_url"),
        # additional support for url payload
        repo_payload.get("git_ssh_url"),
        repo_payload.get("git_http_url"),
        repo_payload.get("url"),
        project_payload.get("git_http_url"),
        project_payload.get("git_ssh_url"),
    )
    # Gitlab, and Bitbucket+Github style for fullname
    names = _strings(
        project_payload.get("path_with_namespace"),
        repo_payload.get("full_name"),
    )

    if not urls and not names:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="repo url or full name not found in payload!",
        )

    return GitChanges(urls=urls, branch=branch, names=names)
