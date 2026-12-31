"""What a request for a scope that is not stored reports.

GET /scopes/{scope_id}/policy and GET /scopes/{scope_id}/data answer such a
request as SCOPES_MISSING_SCOPE says. Either way it counts
opal_server.scopes.missing_scope and, with SCOPES_MISSING_SCOPE_WEBHOOK_URL
set, the worker POSTs the scope's id there, so that whatever writes the
scopes can put the record back: once per scope per window, or sooner when the
POST failed, in a task of its own, so the request never waits for the webhook
nor fails with it.
"""

import asyncio
import datetime as dt
import ipaddress
import os
import time
from collections import Counter, OrderedDict
from enum import StrEnum
from functools import partial
from http import HTTPStatus
from typing import NamedTuple
from urllib.parse import urlsplit

import aiohttp
from opal_common.http_utils import redact_sensitive_text
from opal_common.logger import logger
from opal_common.monitoring import metrics
from opal_server.config import opal_server_config
from opal_server.ws_refusals import is_new_to

MISSING_SCOPE_METRIC = "opal_server.scopes.missing_scope"
WEBHOOK_METRIC = "opal_server.scopes.missing_scope_webhook"

# One POST per scope per this many seconds per worker. The published
# descriptions say "5 minutes", "10 seconds", "a 5-second timeout", "100 in all"
# and "once a minute".
_WEBHOOK_WINDOW_SECONDS = 300.0
# The same after a POST that did not get a 2xx answer, from when it began.
_WEBHOOK_FAILED_WINDOW_SECONDS = 10.0
_WEBHOOK_TIMEOUT_SECONDS = 5.0
# POSTs under way at once per worker: a receiver that is slow must not
# collect one task per missing scope.
_WEBHOOK_MAX_INFLIGHT = 100
# Scopes remembered as posted within the window, the oldest forgotten first:
# one forgotten early can be posted again inside its window.
_WEBHOOK_TRACKED_MAX = 10_000
# A worker logs one failed POST in this many seconds, and the others at DEBUG.
_FAILURE_LOG_SECONDS = 60.0
# The processes that logged the WARNING of a credential sent over http://
# (validate_missing_scope_settings): `opal-server run` with one worker checks
# the settings again in the worker, in the same process; a worker forked after
# the checks logs its own.
_cleartext_webhook_warned_pids: set[int] = set()


class MissingScopeMode(StrEnum):
    """What a missing scope's policy and data requests answer."""

    default = "default"
    not_found = "not_found"


def _now() -> float:
    return time.monotonic()


def missing_scope_mode() -> MissingScopeMode:
    """SCOPES_MISSING_SCOPE, which the settings load reads as one of the modes."""
    return MissingScopeMode(opal_server_config.SCOPES_MISSING_SCOPE)


def validate_missing_scope_settings() -> None:
    """Stop a scopes server whose missing-scope settings cannot work.

    Logs a WARNING, once per process, and refuses nothing, when the webhook
    URL is http:// to a host other than localhost or a loopback address
    while the token or the URL's credentials are set: each POST would carry
    them unencrypted. Neither the token nor the URL's credentials go into
    an error or the WARNING. Every refusal is raised on every call.

    Raises:
        ValueError: the webhook URL is not an http:// or https:// URL with a
            host, or carries a user name or a password while the token is
            set; the token is set without the URL.
    """
    if not opal_server_config.SCOPES:
        return
    url = opal_server_config.SCOPES_MISSING_SCOPE_WEBHOOK_URL or ""
    token = opal_server_config.SCOPES_MISSING_SCOPE_WEBHOOK_TOKEN or ""
    if not url:
        if token:
            msg = (
                "OPAL_SCOPES_MISSING_SCOPE_WEBHOOK_TOKEN is set without "
                "OPAL_SCOPES_MISSING_SCOPE_WEBHOOK_URL: set the URL, or unset the token"
            )
            raise ValueError(msg)
        return
    try:
        parts = urlsplit(url)
        # .port raises on a port that is not a number in range.
        scheme, host, username, password, _ = (
            parts.scheme.lower(),
            parts.hostname or "",
            parts.username,
            parts.password,
            parts.port,
        )
    except ValueError:
        scheme, host, username, password = "", "", None, None
    if scheme not in ("http", "https") or not host:
        msg = (
            f"OPAL_SCOPES_MISSING_SCOPE_WEBHOOK_URL ({_shown(url)}) is not an "
            "http:// or https:// URL with a host"
        )
        raise ValueError(msg)
    # aiohttp sends a URL's user info, a user name alone or an empty password
    # too, as a Basic Authorization header, and refuses to send it beside the
    # token's: every POST would fail. "https://@host" carries none.
    has_credentials = bool(username) or password is not None
    if has_credentials and token:
        msg = (
            f"OPAL_SCOPES_MISSING_SCOPE_WEBHOOK_URL ({_shown(url)}) carries a "
            "user name or a password and OPAL_SCOPES_MISSING_SCOPE_WEBHOOK_TOKEN "
            "is set: a POST carries one of them, so drop one"
        )
        raise ValueError(msg)
    if (
        scheme == "http"
        and (token or bool(username) or bool(password))
        and not _is_loopback(host)
        and os.getpid() not in _cleartext_webhook_warned_pids
    ):
        _cleartext_webhook_warned_pids.add(os.getpid())
        logger.warning(
            "OPAL_SCOPES_MISSING_SCOPE_WEBHOOK_URL ({url}) is http:// to a host that "
            "is neither localhost nor a loopback address, so each POST sends "
            "{credential} unencrypted and anyone on the network path can read it. "
            "Set an https:// URL: over http://, OPAL_SCOPES_MISSING_SCOPE_WEBHOOK_TOKEN "
            "and the credentials in the URL travel in clear.",
            url=_shown(url),
            credential="its Bearer token" if token else "the credentials in the URL",
        )


def _is_loopback(host: str) -> bool:
    """Whether ``host``, as urlsplit gives it, is localhost or a loopback address.

    A POST to such a host never leaves this host.
    """
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _shown(url: str) -> str:
    """What is logged of the webhook URL: its scheme, host and port.

    A webhook's path or query often holds its secret, and its user info a
    password.
    """
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return "a URL that does not parse"
    if not parts.scheme or host is None or host == "":
        return "a URL with no scheme or no host"
    if ":" in host:
        host = f"[{host}]"
    return f"{parts.scheme}://{host}" + (f":{port}" if port is not None else "")


def _after_the_host(url: str) -> list[str]:
    """The parts of ``url`` after its host that are never logged.

    They are its path with the query and fragment, and its path alone.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return []
    tail = url.split(parts.netloc, 1)[-1] if parts.netloc else ""
    return [part for part in (tail, parts.path) if len(part) > 1]


class _FailureLog:
    """Logs a worker's failed POSTs: one a minute for each level, and the others at DEBUG."""

    def __init__(self) -> None:
        # level -> when a line was last logged at it.
        self._logged: dict[str, float] = {}
        # level -> the failures since then.
        self._failed: Counter[str] = Counter()

    def failed(self, level: str, scope_id: str, url: str, detail: str) -> None:
        """Log that ``scope_id`` was not posted to ``url``, and why."""
        self._failed[level] += 1
        note = ""
        if is_new_to(self._logged, level, _now(), _FAILURE_LOG_SECONDS):
            count = self._failed.pop(level)
            note = f" (failed since the last such line: {count}; logged once a minute at most)"
        logger.log(
            level if note else "DEBUG",
            "Missing-scope webhook could not report scope {scope_id} to {url}: {detail}{note}",
            scope_id=scope_id,
            url=_shown(url),
            detail=detail,
            note=note,
        )


class _Posted(NamedTuple):
    """A scope's last POST."""

    began: float
    # Seconds from then until the scope may be posted again.
    window: float


class MissingScopeReporter:
    """Counts each request for a scope that is not stored and posts it to the webhook.

    One per worker. Lives on the event loop: ``report`` runs between awaits, so its
    bookkeeping needs no lock.
    """

    def __init__(self) -> None:
        # scope id -> its last POST, the one that began first in front, whether it
        # failed or not.
        self._posted: OrderedDict[str, _Posted] = OrderedDict()
        # scope id -> its POST under way, one at most. Referenced here until they
        # end: the event loop keeps only weak references to tasks.
        self._posts: dict[str, asyncio.Task[bool]] = {}
        self._failures = _FailureLog()

    def report(self, scope_id: str, route: str) -> None:
        """Count a request for a scope that is not stored, and post the scope.

        Counts a request of ``route`` (policy or data) for ``scope_id``, which
        is not stored, and posts it unless this worker is posting that scope or
        posted it within the window, which is shorter after a POST that failed.
        Returns at once: the POST runs in a task of its own.

        Args:
            scope_id: The id of the scope that is not stored.
            route: The route that was requested, ``policy`` or ``data``.
        """
        # Not tagged with the scope id: a series per scope would be unbounded
        # (a store loss makes one per stored scope, and with authentication off
        # every invented id makes one). The WARNING and the POST name it.
        metrics.increment(MISSING_SCOPE_METRIC, tags={"route": route})
        url = opal_server_config.SCOPES_MISSING_SCOPE_WEBHOOK_URL or ""
        if not url:
            return
        now = _now()
        self._forget_posted_before(now - _WEBHOOK_WINDOW_SECONDS)
        if scope_id in self._posts:
            return
        posted = self._posted.get(scope_id)
        if posted is not None and now < posted.began + posted.window:
            return
        if len(self._posts) >= _WEBHOOK_MAX_INFLIGHT:
            # Not remembered as posted: a later request for it posts it.
            metrics.increment(WEBHOOK_METRIC, tags={"outcome": "shed"})
            return
        self._posted.pop(scope_id, None)  # its new POST is the last to have begun
        self._posted[scope_id] = _Posted(now, _WEBHOOK_WINDOW_SECONDS)
        while len(self._posted) > _WEBHOOK_TRACKED_MAX:
            self._posted.popitem(last=False)
        body = {
            "scope_id": scope_id,
            "route": route,
            "seen_at": dt.datetime.now(dt.UTC).isoformat(timespec="milliseconds"),
        }
        token = opal_server_config.SCOPES_MISSING_SCOPE_WEBHOOK_TOKEN
        post = asyncio.get_running_loop().create_task(_post(url, token, body, self._failures))
        self._posts[scope_id] = post
        post.add_done_callback(partial(self._post_done, url, token, scope_id))

    def _forget_posted_before(self, cutoff: float) -> None:
        while self._posted:
            scope_id, posted = next(iter(self._posted.items()))
            if posted.began > cutoff:
                return
            del self._posted[scope_id]

    def _post_done(
        self, url: str, token: str | None, scope_id: str, post: asyncio.Task[bool]
    ) -> None:
        del self._posts[scope_id]
        error = None if post.cancelled() else post.exception()
        if error is not None:
            # _post handles every failure of the POST itself; this is a bug.
            metrics.increment(WEBHOOK_METRIC, tags={"outcome": "error"})
            self._failures.failed("ERROR", scope_id, url, _describe(error, url, token))
        sent = not post.cancelled() and error is None and post.result()
        posted = self._posted.get(scope_id)
        if not sent and posted is not None:
            # In its place: it still began when it did.
            self._posted[scope_id] = posted._replace(window=_WEBHOOK_FAILED_WINDOW_SECONDS)


def _describe(error: BaseException, url: str, token: str | None) -> str:
    """``error`` as text with no credential.

    Of the URL only what ``_shown`` shows, no token, no Authorization value.
    """
    text = f"{type(error).__name__}: {error}".replace(url, _shown(url))
    for part in _after_the_host(url):
        text = text.replace(part, "/...")
    text = redact_sensitive_text(text)
    if token is not None and token != "":
        text = text.replace(token, "***")
    return text


async def _post(url: str, token: str | None, body: dict[str, str], failures: _FailureLog) -> bool:
    """POST ``body`` to the webhook once, and count and log how it went.

    Returns:
        Whether the webhook answered 2xx.
    """
    headers = {"Authorization": f"Bearer {token}"} if token is not None and token != "" else {}
    scope_id = body["scope_id"]
    timeout = aiohttp.ClientTimeout(total=_WEBHOOK_TIMEOUT_SECONDS)
    try:
        # Not followed: a redirect would carry the token to wherever it
        # points. A 3xx is a rejection.
        async with (
            aiohttp.ClientSession(timeout=timeout) as session,
            session.post(url, json=body, headers=headers, allow_redirects=False) as response,
        ):
            status = response.status
    except TimeoutError:
        outcome, detail = "timeout", f"no answer in {_WEBHOOK_TIMEOUT_SECONDS:g}s"
    except (aiohttp.ClientError, OSError) as error:
        outcome, detail = "failed", _describe(error, url, token)
    else:
        if HTTPStatus.OK <= status < HTTPStatus.MULTIPLE_CHOICES:
            metrics.increment(WEBHOOK_METRIC, tags={"outcome": "sent"})
            logger.debug(
                "Reported missing scope {scope_id} to {url}",
                scope_id=scope_id,
                url=_shown(url),
            )
            return True
        outcome, detail = "rejected", f"it answered {status}"
    metrics.increment(WEBHOOK_METRIC, tags={"outcome": outcome})
    failures.failed("WARNING", scope_id, url, detail)
    return False
