import hashlib
import hmac
import math
import re
import time
from collections import OrderedDict, deque
from typing import TYPE_CHECKING, Any, NamedTuple

from fastapi import HTTPException, Request, status
from opal_common.logger import logger
from opal_common.schemas.webhook import GitWebhookRequestParams, SecretTypeEnum
from opal_server.config import opal_server_config
from pydantic import BaseModel

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

# How long a failed webhook authentication counts toward the limits.
AUTH_FAILURE_WINDOW_SECONDS = 60
# How many addresses' failures are logged in one such time, each address's once.
_MAX_LOGGED_ADDRESSES = 10

# How long a server worker remembers a signed webhook body it accepted, and how
# many such bodies at most: the signature covers the body only, so anyone who
# saw a signed delivery could send it again.
REPEATED_DELIVERY_WINDOW_SECONDS = 600
REPEATED_DELIVERY_MAX_BODIES = 1024

# The request.state attribute that holds a delivery whose signature verified.
_SIGNED_DELIVERY = "opal_signed_webhook_delivery"


class _AuthFailures:
    """The failed webhook authentications of the last ``AUTH_FAILURE_WINDOW_SECONDS``.

    They are counted per peer address and in all, in one server worker.

    Once an address has ``per_address`` of them, or all addresses together
    ``total``, a failure from that address (or from any address) is past the
    limit until the oldest counted one is out of the window. It is not counted:
    no more than ``total`` are ever held. None (or 0) turns a limit off.
    """

    def __init__(
        self,
        per_address: int | None,
        total: int | None,
        clock: Callable[[], float],
    ) -> None:
        self._per_address = per_address or None
        self._total = total or None
        self._clock = clock
        # (when, address), oldest first; and each address's times, oldest first.
        self._all: deque[tuple[float, str]] = deque()
        self._by_address: dict[str, deque[float]] = {}
        # When each address's failure was logged, oldest first.
        self._logged: dict[str, float] = {}

    def _forget_old(self, now: float) -> None:
        while self._all and self._all[0][0] <= now - AUTH_FAILURE_WINDOW_SECONDS:
            _, address = self._all.popleft()
            times = self._by_address[address]
            times.popleft()
            if not times:
                del self._by_address[address]

    def retry_after(self, address: str) -> int | None:
        """Seconds until a failure from ``address`` is counted again; None to count it now."""
        now = self._clock()
        self._forget_old(now)
        times = self._by_address.get(address, deque())
        if self._per_address is not None and times and len(times) >= self._per_address:
            return max(1, math.ceil(times[0] + AUTH_FAILURE_WINDOW_SECONDS - now))
        if self._total is not None and len(self._all) >= self._total:
            oldest = self._all[0][0]
            return max(1, math.ceil(oldest + AUTH_FAILURE_WINDOW_SECONDS - now))
        return None

    def _log(self, now: float, address: str, reason: str) -> None:
        """Log a failed authentication, unless too many are logged already."""
        while self._logged:
            oldest = next(iter(self._logged))
            if self._logged[oldest] > now - AUTH_FAILURE_WINDOW_SECONDS:
                break
            del self._logged[oldest]
        if address in self._logged or len(self._logged) >= _MAX_LOGGED_ADDRESSES:
            return
        self._logged[address] = now
        logger.warning(
            "Refused a webhook from {address} with 401: {reason} Its secret must be the one in "
            "OPAL_POLICY_REPO_WEBHOOK_SECRET. The address is logged at most once a minute.",
            address=address,
            reason=reason,
        )

    def failed(self, address: str, reason: str) -> None:
        """Count a failed authentication, and log a WARNING of it and of a limit it reaches.

        Args:
            address: Where the webhook came from.
            reason: Why it failed, as the sender was told.
        """
        now = self._clock()
        self._log(now, address, reason)
        self._all.append((now, address))
        times = self._by_address.setdefault(address, deque())
        times.append(now)
        if self._per_address is not None and len(times) == self._per_address:
            logger.warning(
                "Webhook authentication failed {count} times in the last minute from "
                "{address}: its webhooks that fail get 429 until the oldest failure is a "
                "minute old (OPAL_POLICY_REPO_WEBHOOK_AUTH_FAILURES_PER_ADDRESS)",
                count=len(times),
                address=address,
            )
        if self._total is not None and len(self._all) == self._total:
            logger.warning(
                "Webhook authentication failed {count} times in the last minute in "
                "all: every webhook that fails gets 429 until the oldest failure is a "
                "minute old (OPAL_POLICY_REPO_WEBHOOK_AUTH_FAILURES_TOTAL)",
                count=len(self._all),
            )


class FirstAnswer(NamedTuple):
    """What the webhook answered to the first delivery of a body."""

    answer: dict[str, Any] | None


class _AcceptedBodies:
    """The answers one server worker gave to the signed webhook bodies it accepted.

    They are those of the last ``REPEATED_DELIVERY_WINDOW_SECONDS``, by the
    SHA-256 digest of the body.

    At most ``REPEATED_DELIVERY_MAX_BODIES`` are held, the oldest dropped
    first. A repeated delivery does not extend a body's window.
    """

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        # digest: (when, first answer), oldest first.
        self._answers: OrderedDict[bytes, tuple[float, FirstAnswer]] = OrderedDict()

    def _forget_old(self) -> float:
        """Drops the bodies that are out of the window; returns the time now."""
        now = self._clock()
        while self._answers:
            when, _ = next(iter(self._answers.values()))
            if when > now - REPEATED_DELIVERY_WINDOW_SECONDS:
                break
            self._answers.popitem(last=False)
        return now

    def first_answer(self, digest: bytes) -> FirstAnswer | None:
        self._forget_old()
        remembered = self._answers.get(digest)
        return None if remembered is None else remembered[1]

    def remember(self, digest: bytes, answer: dict[str, Any] | None) -> None:
        now = self._forget_old()
        self._answers.setdefault(digest, (now, FirstAnswer(answer)))
        while len(self._answers) > REPEATED_DELIVERY_MAX_BODIES:
            self._answers.popitem(last=False)

    def forget(self, digest: bytes) -> None:
        self._answers.pop(digest, None)


class SignedDelivery:
    """A webhook delivery whose body's signature verified.

    Its server worker remembers the answer to the body for
    ``REPEATED_DELIVERY_WINDOW_SECONDS``, so that the same body, sent again,
    gets that answer and starts no new policy check.
    """

    def __init__(self, accepted: _AcceptedBodies, body: bytes) -> None:
        self._accepted = accepted
        self._digest = hashlib.sha256(body).digest()

    def first_answer(self) -> FirstAnswer | None:
        """Return the answer to this body's first delivery in the window.

        Returns:
            The answer, or None when the worker has not accepted the body in the
            window.
        """
        return self._accepted.first_answer(self._digest)

    def remember(self, answer: dict[str, Any] | None) -> None:
        """Remember the answer to this body; one already remembered stays.

        Args:
            answer: The webhook's answer to this body.
        """
        self._accepted.remember(self._digest, answer)

    def forget(self) -> None:
        """Forget this body, so that its next delivery is answered anew."""
        self._accepted.forget(self._digest)


def signed_delivery(request: Request) -> SignedDelivery | None:
    """Return the request's delivery when its body's signature verified.

    Args:
        request: The webhook request.

    Returns:
        The delivery, or None with a secret of the token type, without a
        secret, or before the check.
    """
    delivery = getattr(request.state, _SIGNED_DELIVERY, None)
    return delivery if isinstance(delivery, SignedDelivery) else None


def validate_git_secret_or_throw_factory(
    webhook_secret: str | None = opal_server_config.POLICY_REPO_WEBHOOK_SECRET,
    webhook_params: GitWebhookRequestParams = opal_server_config.POLICY_REPO_WEBHOOK_PARAMS,
    failures_per_address: int | None = None,
    failures_total: int | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> Callable[[Request], Awaitable[bool]]:
    """Factory function to create secret validator dependency according to config.

    Args:
        webhook_secret (Optional[ str ], optional): The secret to validate. None or ""
            takes every webhook. Defaults to opal_server_config.POLICY_REPO_WEBHOOK_SECRET.
        webhook_params (GitWebhookRequestParams, optional):The webhook configuration -
            including how to parse the secret. Defaults to
            opal_server_config.POLICY_REPO_WEBHOOK_PARAMS.
        failures_per_address (Optional[int]): After how many failed checks in a
            minute an address's next one is answered 429, not 401. Defaults to
            POLICY_REPO_WEBHOOK_AUTH_FAILURES_PER_ADDRESS; 0 for no limit.
        failures_total (Optional[int]): The same for the failed checks of all
            addresses together. Defaults to
            POLICY_REPO_WEBHOOK_AUTH_FAILURES_TOTAL; 0 for no limit.
        clock (Callable[[], float]): Monotonic seconds, for the windows of
            the failures and of the accepted signed bodies.

    Returns:
        validate_git_secret_or_throw (async function)
    """
    failures = _AuthFailures(
        per_address=(
            opal_server_config.POLICY_REPO_WEBHOOK_AUTH_FAILURES_PER_ADDRESS
            if failures_per_address is None
            else failures_per_address
        ),
        total=(
            opal_server_config.POLICY_REPO_WEBHOOK_AUTH_FAILURES_TOTAL
            if failures_total is None
            else failures_total
        ),
        clock=clock,
    )
    accepted = _AcceptedBodies(clock)

    async def validate_git_secret_or_throw(request: Request) -> bool:
        """Authenticates a request from a git service webhook system.

        It checks that the request contains a valid signature (i.e: via the
        secret stored on github) or a valid token (as stored in Gitlab).

        A check that fails is answered 401, or 429 after too many in the last
        minute (``_AuthFailures``). The limit stops no webhook with the right
        secret: a git service sends a push once, and may share its address, a
        proxy's, with senders that fail.

        A body whose signature verified is handed to the route as a
        ``SignedDelivery`` (see ``signed_delivery``).
        """
        if webhook_secret is None or webhook_secret == "":
            # webhook can be configured without secret (not recommended but quite possible)
            return True
        try:
            return await _check_secret(request, webhook_secret, webhook_params, accepted)
        except HTTPException as error:
            if error.status_code != status.HTTP_401_UNAUTHORIZED:
                raise
            address = request.client.host if request.client else "unknown"
            retry_after = failures.retry_after(address)
            if retry_after is None:
                failures.failed(address, error.detail)
                raise
            logger.debug(
                "Refused a webhook from {address}: too many failed authentications",
                address=address,
            )
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many failed webhook authentications; retry later",
                headers={"Retry-After": str(retry_after)},
            ) from error

    return validate_git_secret_or_throw


async def _check_secret(
    request: Request,
    webhook_secret: str,
    webhook_params: GitWebhookRequestParams,
    accepted: _AcceptedBodies,
) -> bool:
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
        setattr(request.state, _SIGNED_DELIVERY, SignedDelivery(accepted, payload))
    # Check secret as token
    elif not hmac.compare_digest(incoming_secret.encode("utf-8"), webhook_secret.encode("utf-8")):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="secret-tokens didn't match!",
        )

    return True


# Init with defaults
validate_git_secret_or_throw = validate_git_secret_or_throw_factory()


class GitChanges(BaseModel):
    """The summary of a webhook as the properties of what has changed on the reporting Git repo.

    urls - the affected repo URLS
    branch - the branch the event affected
    """

    urls: list[str] = []
    branch: str | None = None
    names: list[str] = []


def _object(payload: dict[str, Any], key: str) -> dict[str, Any]:
    """``payload[key]`` when it is a JSON object, else an empty one."""
    value = payload.get(key)
    return value if isinstance(value, dict) else {}


def _strings(*values: object) -> list[str]:
    """The distinct strings among ``values``; anything else is left out."""
    return list({value for value in values if isinstance(value, str)})


async def _json_object(request: Request) -> dict[str, Any]:
    """The request's body as a JSON object.

    Raises:
        HTTPException: 400, when the body is not JSON, is nested too deep to
            parse, or is not a JSON object.
    """
    try:
        payload = await request.json()
    except (ValueError, RecursionError) as error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The webhook body is not JSON",
        ) from error
    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The webhook body must be a JSON object",
        )
    return payload


async def extracted_git_changes(request: Request) -> GitChanges:
    """Extracts the repo url from a webhook request payload.

    Used to make sure that the webhook was triggered on *our* monitored
    repo.

    This functions search for common patterns for where the affected URL
    may appear in the webhook. A field of another type than the patterns
    expect counts as missing.

    Args:
        request: The webhook request.

    Returns:
        The urls, full names and branch the webhook names.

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

    branch = ref.removeprefix("refs/heads/") if isinstance(ref, str) else None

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
