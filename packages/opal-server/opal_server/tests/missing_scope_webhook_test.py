"""The missing-scope webhook.

With OPAL_SCOPES_MISSING_SCOPE_WEBHOOK_URL set, a request for a scope
that is not stored makes the worker POST {"scope_id", "route",
"seen_at"} to that URL, with OPAL_SCOPES_MISSING_SCOPE_WEBHOOK_TOKEN as
a Bearer token: at most once per scope per five minutes per worker, in
a task of its own that the request does not wait for, with a five-second
timeout, counted by outcome in opal_server.scopes.missing_scope_webhook.
There is no retry: after a POST that failed, the next request for the
scope posts it again, ten seconds after that POST began or later. Failed
POSTs log one WARNING a minute per worker.
The token is never logged; the URL is logged masked. A scopes server
whose URL is plain http:// to a host other than localhost or a loopback
address, with the token or credentials in the URL set, logs a WARNING
at start and starts anyway. One whose URL carries a user name or a
password beside the token does not start: aiohttp would refuse every
POST.

The receiver is a real HTTP server on localhost.
"""

import asyncio
import datetime as dt
import json
import socket
import time
from collections.abc import AsyncIterator, Callable
from types import CoroutineType
from typing import Any, Never, cast

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.monitoring import metrics
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.tests.loop_clock import LoopClock
from opal_common.tests.redaction_fixtures import CapturedLogs, capture_logs
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.scopes import missing_scope
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.scope_repository import ScopeNotFoundError, ScopeRepository
from opal_server.tests.scope_fakes import NO_PUBSUB_ENDPOINT, UNUSED_SCOPES_SERVICE
from opal_server.tests.scope_fakes import DisabledAuthenticator as _Authenticator

_TOKEN = "hunter2-webhook-token"
_OUTCOMES = "opal_server.scopes.missing_scope_webhook"
_NOT_REPORTED = "Missing-scope webhook could not report scope "

# Each metrics.increment call: the metric and its tags.
_Counted = list[tuple[str, dict[str, str] | None]]


class _Receiver:
    """Records each POST, then answers it ``status`` once ``answers`` is set."""

    def __init__(self) -> None:
        self.posts: list[dict[str, Any]] = []
        self.answers = asyncio.Event()
        self.answers.set()
        self.status = 204
        # Set: answer each POST with a 307 to this URL.
        self.redirect_to = ""
        self.url = ""
        self._runner: web.AppRunner | None = None

    async def _handle(self, request: web.Request) -> web.Response:
        self.posts.append(
            {
                "path": request.path_qs,
                "authorization": request.headers.get("Authorization"),
                "content_type": request.content_type,
                "body": await request.json(),
            }
        )
        await self.answers.wait()
        if self.redirect_to:
            return web.Response(status=307, headers={"Location": self.redirect_to})
        return web.Response(status=self.status)

    async def start(self) -> None:
        app = web.Application()
        app.router.add_post("/{path:.*}", self._handle)
        # A held answer ends with its client, and a stop does not wait for it.
        # No access log: it would write the URL the server was posted to.
        self._runner = web.AppRunner(
            app, handler_cancellation=True, shutdown_timeout=1.0, access_log=None
        )
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = self._runner.addresses[0][1]
        self.origin = f"http://127.0.0.1:{port}"
        self.url = f"{self.origin}/missing"

    async def stop(self) -> None:
        assert self._runner is not None, "the receiver was never started"
        await self._runner.cleanup()


@pytest_asyncio.fixture
async def receiver(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Receiver]:
    """A receiver at the webhook URL.

    A POST to it has an hour: one times out only when a test says so (_the_timeout_passes).
    """
    monkeypatch.setattr(missing_scope, "_WEBHOOK_TIMEOUT_SECONDS", 3600.0)
    server = _Receiver()
    await server.start()
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE_WEBHOOK_URL", server.url)
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE_WEBHOOK_TOKEN", _TOKEN)
    yield server
    await server.stop()


@pytest.fixture(autouse=True)
def _not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE", "not_found")
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE_WEBHOOK_URL", None)
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE_WEBHOOK_TOKEN", None)


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> _Counted:
    calls: _Counted = []
    monkeypatch.setattr(
        metrics, "increment", lambda metric, tags=None: calls.append((metric, tags))
    )
    return calls


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The reporter's clock, moved by hand."""
    now = [1000.0]
    monkeypatch.setattr(missing_scope, "_now", lambda: now[0])
    return now


@pytest_asyncio.fixture
async def loop_errors() -> list[dict[str, Any]]:
    """What the event loop reports, such as an error in the callback of a POST that ended."""
    errors: list[dict[str, Any]] = []
    asyncio.get_running_loop().set_exception_handler(lambda _loop, error: errors.append(error))
    return errors


def _outcomes(counted: _Counted) -> list[str]:
    outcomes: list[str] = []
    for metric, tags in counted:
        if metric == _OUTCOMES:
            assert tags is not None, f"{_OUTCOMES} was counted with no tags"
            outcomes.append(tags["outcome"])
    return outcomes


async def _until(condition: Callable[[], object], seconds: float = 30.0) -> None:
    """Wait for ``condition``.

    The timeout only turns a wait for something that never comes into a failure.
    """
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.01)


def _is_post(task: asyncio.Task[object]) -> bool:
    coro = task.get_coro()
    return isinstance(coro, CoroutineType) and coro.__name__ == "_post"


async def _posts_end() -> None:
    """Wait for the POSTs under way.

    A request starts its POST before it is answered, so none of the requests answered so far posts
    after this.
    """
    posts = [t for t in asyncio.all_tasks() if _is_post(t)]
    async with asyncio.timeout(30):
        await asyncio.gather(*posts, return_exceptions=True)


def _the_timeout_passes() -> None:
    """The event loop's clock jumps past the timeout of the POSTs under way.

    (aiohttp ends a long one on a whole second).
    """
    LoopClock().advance(missing_scope._WEBHOOK_TIMEOUT_SECONDS + 1.0)


class _Scopes:
    async def get(self, scope_id: str) -> Never:
        raise ScopeNotFoundError(scope_id)


def _client() -> AsyncClient:
    app = FastAPI()
    app.include_router(
        init_scope_router(
            cast(ScopeRepository, _Scopes()),
            cast(JWTAuthenticator, _Authenticator()),
            NO_PUBSUB_ENDPOINT,
            UNUSED_SCOPES_SERVICE,
        ),
        prefix="/scopes",
    )
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://opal")


def _closed_port_url() -> str:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return f"http://127.0.0.1:{port}/missing"


@pytest.mark.asyncio
async def test_the_webhook_gets_the_scope_the_route_and_when_with_the_token(
    receiver: _Receiver, counted: _Counted
) -> None:
    before = dt.datetime.now(dt.UTC)
    async with _client() as client:
        response = await client.get("/scopes/ghost/policy")
        await _until(lambda: _outcomes(counted))
    after = dt.datetime.now(dt.UTC)

    assert response.status_code == 404
    [post] = receiver.posts
    assert post["path"] == "/missing"
    assert post["authorization"] == f"Bearer {_TOKEN}"
    assert post["content_type"] == "application/json"
    body = post["body"]
    assert set(body) == {"scope_id", "route", "seen_at"}
    assert (body["scope_id"], body["route"]) == ("ghost", "policy")
    seen_at = dt.datetime.fromisoformat(body["seen_at"])
    assert seen_at.utcoffset() == dt.timedelta(0)
    # In UTC, as it already is: an aware datetime, for the comparison.
    seen_at = seen_at.astimezone(dt.UTC)
    assert before - dt.timedelta(seconds=1) <= seen_at <= after
    assert _outcomes(counted) == ["sent"]


@pytest.mark.asyncio
async def test_once_per_scope_per_five_minutes(
    receiver: _Receiver, counted: _Counted, clock: list[float]
) -> None:
    async with _client() as client:
        for route in ("policy", "data", "policy"):
            await client.get(f"/scopes/ghost/{route}")
        await _posts_end()
        await client.get("/scopes/phantom/data")
        await _posts_end()
        clock[0] += 299.0
        await client.get("/scopes/ghost/data")
        clock[0] += 1.0
        await client.get("/scopes/ghost/data")
        await _posts_end()

    assert [(p["body"]["scope_id"], p["body"]["route"]) for p in receiver.posts] == [
        ("ghost", "policy"),
        ("phantom", "data"),
        ("ghost", "data"),
    ]
    assert _outcomes(counted) == ["sent"] * 3


class _BrokenSession:
    """In place of aiohttp's session: a fault that is not a failure of the POST."""

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        msg = "a fault of its own"
        raise RuntimeError(msg)


async def _a_post_that_ends(
    how: str,
    client: AsyncClient,
    receiver: _Receiver,
    monkeypatch: pytest.MonkeyPatch,
    clock: list[float],
) -> None:
    """Ask for the scope ``ghost``, whose POST ends as ``how`` says; the next ones work.

    One that times out or is cancelled takes five seconds.
    """
    with monkeypatch.context() as patch:
        if how == "rejected":
            patch.setattr(receiver, "status", 500)
        elif how == "redirected":
            patch.setattr(receiver, "redirect_to", f"{receiver.origin}/elsewhere")
        elif how == "failed":
            patch.setattr(
                opal_server_config, "SCOPES_MISSING_SCOPE_WEBHOOK_URL", _closed_port_url()
            )
        elif how == "error":
            patch.setattr(missing_scope.aiohttp, "ClientSession", _BrokenSession)
        else:
            patch.setattr(receiver, "answers", asyncio.Event())
        await client.get("/scopes/ghost/data")
        if how == "timeout":
            await _until(lambda: receiver.posts)
            clock[0] += 5.0
            _the_timeout_passes()
        elif how == "cancelled":
            await _until(lambda: receiver.posts)
            clock[0] += 5.0
            for task in asyncio.all_tasks():
                if _is_post(task):
                    task.cancel()
        await _posts_end()


@pytest.mark.parametrize(
    "how", ["rejected", "redirected", "timeout", "failed", "cancelled", "error"], ids=lambda h: h
)
@pytest.mark.asyncio
@pytest.mark.usefixtures("counted")
async def test_a_scope_whose_post_failed_is_posted_again_ten_seconds_after_it_began(
    receiver: _Receiver, clock: list[float], monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """At the next request for it, and not before; the POST that then works counts for 5 minutes.

    Mutation: the window of a POST that worked after each one holds the scope back for the
    5 minutes; no window after a failure posts it at each request; counting the 10 seconds
    from the end of a slow POST posts it later.
    """
    began = clock[0]
    posted: list[float] = []
    async with _client() as client:
        await _a_post_that_ends(how, client, receiver, monkeypatch, clock)
        receiver.posts.clear()
        for seconds in (5.0, 9.9, 10.0, 20.0, 309.9, 310.0):
            clock[0] = began + seconds
            await client.get("/scopes/ghost/data")
            await _posts_end()
            posted += [seconds] * len(receiver.posts)
            receiver.posts.clear()

    assert posted == [10.0, 310.0]


@pytest.mark.asyncio
async def test_a_post_cancelled_at_the_server_s_stop_is_neither_counted_nor_logged(
    receiver: _Receiver,
    counted: _Counted,
    clock: list[float],
    monkeypatch: pytest.MonkeyPatch,
    loop_errors: list[dict[str, Any]],
) -> None:
    """Mutation: taking the cancellation for a fault of the server's own logs an ERROR."""
    with capture_records() as logs:
        async with _client() as client:
            await _a_post_that_ends("cancelled", client, receiver, monkeypatch, clock)

    assert _outcomes(counted) == []
    assert starting_with(logs.emitted, _NOT_REPORTED) == []
    assert loop_errors == []


@pytest.mark.parametrize(("status", "outcome"), [(204, "sent"), (500, "rejected")])
@pytest.mark.asyncio
async def test_a_scope_is_not_posted_while_its_last_post_is_under_way(
    receiver: _Receiver,
    counted: _Counted,
    clock: list[float],
    monkeypatch: pytest.MonkeyPatch,
    loop_errors: list[dict[str, Any]],
    *,
    status: int,
    outcome: str,
) -> None:
    """However long the POST takes, and also once the limit has forgotten the scope.

    Mutation: looking at the scopes remembered only, both requests for ghost post it again;
    expecting to find a scope whose POST failed among those remembered is an error.
    """
    monkeypatch.setattr(missing_scope, "_WEBHOOK_TRACKED_MAX", 1)
    receiver.status = status
    receiver.answers.clear()

    async with _client() as client:
        await client.get("/scopes/ghost/data")
        await client.get("/scopes/phantom/data")  # ghost is forgotten
        await client.get("/scopes/ghost/data")
        clock[0] += 300.0
        await client.get("/scopes/ghost/data")
        await _until(lambda: len(receiver.posts) >= 2)
        receiver.answers.set()
        await _posts_end()

        assert sorted(p["body"]["scope_id"] for p in receiver.posts) == ["ghost", "phantom"]
        assert _outcomes(counted) == [outcome] * 2

        await client.get("/scopes/ghost/data")
        await _posts_end()

    assert _outcomes(counted) == [outcome] * 3
    assert loop_errors == []


def _scopes_posted(receiver: _Receiver) -> list[str]:
    return [post["body"]["scope_id"] for post in receiver.posts]


@pytest.mark.asyncio
@pytest.mark.usefixtures("counted")
async def test_a_scope_posted_again_is_the_last_to_be_forgotten(
    receiver: _Receiver, clock: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The limit forgets the scope whose last POST began first.

    Mutation: leaving ghost where its failed POST had put it, it is forgotten before b, and
    posted a third time.
    """
    monkeypatch.setattr(missing_scope, "_WEBHOOK_TRACKED_MAX", 2)

    async with _client() as client:
        await _a_post_that_ends("rejected", client, receiver, monkeypatch, clock)
        for seconds, scope_id in ((1.0, "b"), (9.0, "ghost"), (1.0, "c"), (1.0, "ghost")):
            clock[0] += seconds
            await client.get(f"/scopes/{scope_id}/data")
            await _posts_end()

    assert _scopes_posted(receiver) == ["ghost", "b", "ghost", "c"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("counted")
async def test_a_post_that_fails_late_keeps_its_scope_s_place(
    receiver: _Receiver, clock: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The limit forgets the scope whose last POST began first, whenever that one failed.

    Mutation: remembering ghost as the last one when its POST fails, the limit forgets b
    instead, and b is posted again inside its window.
    """
    monkeypatch.setattr(missing_scope, "_WEBHOOK_TRACKED_MAX", 2)
    held = receiver.answers
    held.clear()
    receiver.status = 500

    async with _client() as client:
        await client.get("/scopes/ghost/data")
        await _until(lambda: receiver.posts)
        receiver.answers = asyncio.Event()
        receiver.answers.set()
        clock[0] += 1.0
        receiver.status = 204
        await client.get("/scopes/b/data")
        await _until(lambda: len(receiver.posts) == 2)
        receiver.status = 500
        held.set()
        await _posts_end()
        receiver.status = 204
        for scope_id in ("c", "b"):
            clock[0] += 1.0
            await client.get(f"/scopes/{scope_id}/data")
            await _posts_end()

    assert _scopes_posted(receiver) == ["ghost", "b", "c"]


@pytest.mark.asyncio
async def test_failed_posts_log_one_warning_a_minute_with_their_number(
    receiver: _Receiver, counted: _Counted, clock: list[float]
) -> None:
    """The WARNING names the last scope that failed and why; each other failure is at DEBUG.

    Mutation: a WARNING for each failure; one without the failures since the last one; the
    minute counted from the last failure.
    """
    start = clock[0]

    async with _client() as client:
        with capture_records() as logs:
            for seconds, scope_id, status in (
                (0.0, "a", 401),
                (1.0, "b", 401),
                (59.9, "c", 401),
                (60.0, "d", 503),
                (61.0, "e", 503),
            ):
                clock[0] = start + seconds
                receiver.status = status
                await client.get(f"/scopes/{scope_id}/data")
                await _posts_end()
    lines = [
        (r["level"].name, r["message"].removeprefix(_NOT_REPORTED))
        for r in starting_with(logs.emitted, _NOT_REPORTED)
    ]

    def note(count: int) -> str:
        return f" (failed since the last such line: {count}; logged once a minute at most)"

    to = receiver.origin
    assert lines == [
        ("WARNING", f"a to {to}: it answered 401{note(1)}"),
        ("DEBUG", f"b to {to}: it answered 401"),
        ("DEBUG", f"c to {to}: it answered 401"),
        ("WARNING", f"d to {to}: it answered 503{note(3)}"),
        ("DEBUG", f"e to {to}: it answered 503"),
    ]
    assert _outcomes(counted) == ["rejected"] * 5


@pytest.mark.asyncio
@pytest.mark.usefixtures("counted", "clock")
async def test_a_fault_of_the_server_s_own_is_an_error_once_a_minute_beside_the_warning(
    receiver: _Receiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation: one limit for both, the WARNING before it leaves the ERROR out."""
    receiver.status = 500

    async with _client() as client:
        with capture_records() as logs:
            await client.get("/scopes/a/data")
            await _posts_end()
            monkeypatch.setattr(missing_scope.aiohttp, "ClientSession", _BrokenSession)
            for scope_id in ("b", "c"):
                await client.get(f"/scopes/{scope_id}/data")
                await _posts_end()

    levels = [r["level"].name for r in starting_with(logs.emitted, _NOT_REPORTED)]
    assert levels == ["WARNING", "ERROR", "DEBUG"]


@pytest.mark.asyncio
async def test_without_a_token_the_post_carries_no_authorization(
    receiver: _Receiver, counted: _Counted, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE_WEBHOOK_TOKEN", None)

    async with _client() as client:
        await client.get("/scopes/ghost/data")
        await _until(lambda: _outcomes(counted))

    assert receiver.posts[0]["authorization"] is None


@pytest.mark.asyncio
async def test_without_a_url_nothing_is_posted(counted: _Counted) -> None:
    async with _client() as client:
        response = await client.get("/scopes/ghost/policy")
        await _posts_end()

    assert response.status_code == 404
    assert _outcomes(counted) == []
    assert all("ghost" not in str(tags) for _, tags in counted)
    assert (
        "opal_server.scopes.missing_scope",
        {"route": "policy"},
    ) in counted


@pytest.mark.asyncio
async def test_a_down_endpoint_neither_delays_nor_fails_the_request(
    counted: _Counted, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The request is answered while its POST is held.

    Mutation: a request that waits for its POST is never answered.
    """
    url = _closed_port_url()
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE_WEBHOOK_URL", url)
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE_WEBHOOK_TOKEN", _TOKEN)
    answered = asyncio.Event()
    post = missing_scope._post

    async def _post_once_answered(*args: Any) -> None:
        await answered.wait()
        await post(*args)

    monkeypatch.setattr(missing_scope, "_post", _post_once_answered)

    with capture_logs() as logs:
        async with _client() as client:
            async with asyncio.timeout(30):
                response = await client.get("/scopes/ghost/policy")
            answered.set()
            await _until(lambda: _outcomes(counted))

    assert response.status_code == 404
    assert _outcomes(counted) == ["failed"]
    [warning] = [line for line in logs.text if "WARNING" in line and "webhook" in line]
    assert "ghost" in warning
    assert url.removesuffix("/missing") in warning
    assert _TOKEN not in logs.combined


@pytest.mark.asyncio
async def test_a_slow_endpoint_neither_delays_nor_fails_the_request(
    receiver: _Receiver, counted: _Counted
) -> None:
    """The endpoint never answers, and the requests are answered all the same.

    Mutation: a request that waits for its POST is never answered.
    """
    receiver.answers.clear()

    with capture_logs() as logs:
        async with _client() as client:
            async with asyncio.timeout(30):
                policy = await client.get("/scopes/ghost/policy")
                data = await client.get("/scopes/phantom/data")
            await _until(lambda: len(receiver.posts) == 2)
            assert _outcomes(counted) == []
            _the_timeout_passes()
            await _until(lambda: len(_outcomes(counted)) == 2)

    assert (policy.status_code, data.status_code) == (404, 404)
    assert _outcomes(counted) == ["timeout", "timeout"]
    assert _TOKEN not in logs.combined


@pytest.mark.asyncio
async def test_an_endpoint_that_refuses_is_counted_and_logged(
    receiver: _Receiver, counted: _Counted
) -> None:
    receiver.status = 401

    with capture_logs() as logs:
        async with _client() as client:
            await client.get("/scopes/ghost/data")
            await _until(lambda: _outcomes(counted))

    assert _outcomes(counted) == ["rejected"]
    [warning] = [line for line in logs.text if "WARNING" in line and "webhook" in line]
    assert "401" in warning
    assert "ghost" in warning
    assert _TOKEN not in logs.combined


@pytest.mark.asyncio
async def test_a_redirect_is_not_followed_and_the_token_goes_nowhere_else(
    receiver: _Receiver, counted: _Counted
) -> None:
    """A redirect is not followed: the POST counts as rejected.

    A redirect would carry the token to wherever it points: the POST
    counts as rejected, and the redirect's target is never posted to.

    Mutation: following redirects posts the scope, with the token, to the
    target and counts it sent.
    """
    receiver.redirect_to = f"{receiver.origin}/elsewhere"

    async with _client() as client:
        await client.get("/scopes/ghost/data")
        await _until(lambda: _outcomes(counted))

    assert _outcomes(counted) == ["rejected"]
    assert [post["path"] for post in receiver.posts] == ["/missing"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("clock")
async def test_at_most_a_hundred_posts_at_once_and_a_shed_scope_is_posted_later(
    receiver: _Receiver, counted: _Counted, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a scope that is due counts as shed.

    Mutation: looking at the limit first counts the requests for ghost, whose POST is under way,
    and for known, which was posted, too.
    """
    monkeypatch.setattr(missing_scope, "_WEBHOOK_MAX_INFLIGHT", 1)

    async with _client() as client:
        await client.get("/scopes/known/policy")
        await _posts_end()
        receiver.answers.clear()
        for scope_id in ("ghost", "ghost", "known", "phantom"):
            await client.get(f"/scopes/{scope_id}/policy")
        assert _outcomes(counted) == ["sent", "shed"]
        receiver.answers.set()
        await _posts_end()
        await client.get("/scopes/phantom/policy")
        await _posts_end()

    assert _outcomes(counted) == ["sent", "shed", "sent", "sent"]
    assert _scopes_posted(receiver) == ["known", "ghost", "phantom"]


def test_the_cap_is_a_hundred() -> None:
    assert missing_scope._WEBHOOK_MAX_INFLIGHT == 100
    assert missing_scope._WEBHOOK_TRACKED_MAX == 10_000
    assert missing_scope._WEBHOOK_WINDOW_SECONDS == 300.0
    assert missing_scope._WEBHOOK_TIMEOUT_SECONDS == 5.0


def test_the_printed_configuration_shows_neither_the_url_nor_the_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The configuration prints both settings as <redacted>.

    A URL's path can hold its secret, which no credential pattern finds, so
    the configuration prints both settings as <redacted>.
    """
    monkeypatch.setenv(
        "OPAL_PRINT_TEST_SCOPES_MISSING_SCOPE_WEBHOOK_URL",
        f"https://backend.example.test{_SECRET_PATH}",
    )
    monkeypatch.setenv("OPAL_PRINT_TEST_SCOPES_MISSING_SCOPE_WEBHOOK_TOKEN", _TOKEN)

    config = OpalServerConfig(prefix="OPAL_PRINT_TEST_")
    printed = json.loads(repr(config))

    url = config.SCOPES_MISSING_SCOPE_WEBHOOK_URL
    assert url is not None
    assert url.endswith(_SECRET_PATH)
    assert printed["SCOPES_MISSING_SCOPE_WEBHOOK_URL"] == "<redacted>"
    assert printed["SCOPES_MISSING_SCOPE_WEBHOOK_TOKEN"] == "<redacted>"
    assert "path-secret-value" not in config.debug_repr()


@pytest.mark.parametrize("status", [204, 500], ids=["sent", "rejected"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("counted")
async def test_the_scopes_remembered_are_bounded(
    receiver: _Receiver, monkeypatch: pytest.MonkeyPatch, clock: list[float], status: int
) -> None:
    """The oldest scope is forgotten first, and may then be posted again inside its window."""
    monkeypatch.setattr(missing_scope, "_WEBHOOK_TRACKED_MAX", 2)
    receiver.status = status

    async with _client() as client:
        for scope_id in ("a", "b", "c", "a", "c"):
            clock[0] += 1.0
            await client.get(f"/scopes/{scope_id}/data")
            await _posts_end()

    assert [p["body"]["scope_id"] for p in receiver.posts] == ["a", "b", "c", "a"]


_SECRET_PATH = "/hooks/path-secret-value"
_SECRET_QUERY = "?token=url-secret-value&key=other-secret-value"


def _secrets_logged(logs: CapturedLogs) -> list[str]:
    return [
        secret
        for secret in (
            _TOKEN,
            "path-secret-value",
            "url-secret-value",
            "other-secret-value",
            "/hooks",
        )
        if secret in logs.combined
    ]


@pytest.mark.parametrize("outcome", ["sent", "rejected", "timeout", "failed"], ids=lambda o: o)
@pytest.mark.asyncio
async def test_only_the_url_s_scheme_host_and_port_are_logged(
    receiver: _Receiver, counted: _Counted, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """A webhook URL often carries its secret in the path or the query."""
    origin = _closed_port_url().removesuffix("/missing")
    if outcome != "failed":
        origin = receiver.origin
    url = f"{origin}{_SECRET_PATH}{_SECRET_QUERY}"
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE_WEBHOOK_URL", url)
    receiver.status = 500 if outcome == "rejected" else 204
    if outcome == "timeout":
        receiver.answers.clear()

    with capture_logs() as logs:
        async with _client() as client:
            await client.get("/scopes/ghost/data")
            if outcome == "timeout":
                await _until(lambda: receiver.posts)
                _the_timeout_passes()
            await _until(lambda: _outcomes(counted))

    assert _outcomes(counted) == [outcome]
    if outcome != "failed":
        assert receiver.posts[0]["path"] == f"{_SECRET_PATH}{_SECRET_QUERY}"
    assert _secrets_logged(logs) == []
    assert len([line for line in logs.text if "ghost" in line and origin in line]) == 1


@pytest.mark.parametrize(
    ("raised", "outcome", "level"),
    [
        (RuntimeError, "error", "ERROR"),
        (aiohttp.ClientConnectionError, "failed", "WARNING"),
    ],
    ids=["fault-of-its-own", "client-error"],
)
@pytest.mark.asyncio
async def test_an_error_s_text_is_logged_without_the_token_or_the_url_s_secret(
    receiver: _Receiver,
    counted: _Counted,
    monkeypatch: pytest.MonkeyPatch,
    *,
    raised: type[Exception],
    outcome: str,
    level: str,
) -> None:
    """An error the POST raises, whatever it says, is logged with the token and URL's secret masked.

    An error the POST raises, whatever it says, is logged with the token and
    the URL's credentials masked.

    Not a failure of the POST (RuntimeError) is an ERROR rather than a
    task exception nobody reads; the request is answered either way.
    """
    url = f"{receiver.origin}{_SECRET_PATH}{_SECRET_QUERY}"
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE_WEBHOOK_URL", url)

    class _Broken:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            msg = f"could not post to {url} ({_SECRET_PATH}) with {_TOKEN}"
            raise raised(msg)

    monkeypatch.setattr(missing_scope.aiohttp, "ClientSession", _Broken)

    with capture_logs() as logs:
        async with _client() as client:
            response = await client.get("/scopes/ghost/policy")
            await _until(lambda: _outcomes(counted))

    assert response.status_code == 404
    assert _outcomes(counted) == [outcome]
    [line] = [line for line in logs.text if level in line and "webhook" in line]
    assert raised.__name__ in line
    assert "ghost" in line
    assert receiver.origin in line
    assert _secrets_logged(logs) == []


# --- the start-up check: a credential over plain http:// ----------------------


def _start_up_warnings(monkeypatch: pytest.MonkeyPatch, url: str, token: str | None) -> list[str]:
    """The WARNING lines the start-up check of a scopes server logs for ``url`` and ``token``.

    It asserts that nothing logged holds a secret.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE_WEBHOOK_URL", url)
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE_WEBHOOK_TOKEN", token)

    with capture_logs() as logs:
        missing_scope.validate_missing_scope_settings()

    assert _secrets_logged(logs) == []
    assert "url-password" not in logs.combined
    return [line for line in logs.text if "WARNING" in line]


@pytest.mark.parametrize(
    "origin",
    [
        "http://backend.example.test",
        "http://backend.example.test:8080",
        "http://10.0.0.5:8080",
        "http://[fd00::5]:8080",
        "http://0.0.0.0:8080",
    ],
    ids=["name", "name-and-port", "private-ipv4", "private-ipv6", "unspecified"],
)
def test_a_token_over_plain_http_to_another_host_is_warned_once(
    monkeypatch: pytest.MonkeyPatch, origin: str
) -> None:
    """A token over plain http:// to another host is warned once.

    The token travels unencrypted: one WARNING names both settings and
    shows the URL's scheme, host and port only.

    Mutation: without the check, the start-up logs nothing.
    """
    url = f"{origin}{_SECRET_PATH}{_SECRET_QUERY}"

    [warning] = _start_up_warnings(monkeypatch, url, _TOKEN)

    assert "OPAL_SCOPES_MISSING_SCOPE_WEBHOOK_URL" in warning
    assert "OPAL_SCOPES_MISSING_SCOPE_WEBHOOK_TOKEN" in warning
    assert f"({origin})" in warning


@pytest.mark.parametrize(
    "userinfo",
    ["hook-user:url-password", ":url-password", "url-password"],
    ids=["user-and-password", "password-only", "user-only"],
)
def test_credentials_in_a_plain_http_url_to_another_host_are_warned_once(
    monkeypatch: pytest.MonkeyPatch, userinfo: str
) -> None:
    """Credentials in a plain http:// URL to another host are warned once.

    Aiohttp sends a URL's user info as a Basic Authorization header,
    which plain http:// carries unencrypted too.
    """
    url = f"http://{userinfo}@backend.example.test{_SECRET_PATH}"

    [warning] = _start_up_warnings(monkeypatch, url, None)

    assert "OPAL_SCOPES_MISSING_SCOPE_WEBHOOK_URL" in warning
    assert "OPAL_SCOPES_MISSING_SCOPE_WEBHOOK_TOKEN" in warning
    assert "(http://backend.example.test)" in warning
    assert "hook-user" not in warning


@pytest.mark.parametrize(
    ("url", "token"),
    [
        (f"https://backend.example.test{_SECRET_PATH}", _TOKEN),
        (f"HTTPS://backend.example.test{_SECRET_PATH}", _TOKEN),
        (f"https://hook-user:url-password@backend.example.test{_SECRET_PATH}", None),
        (f"https://hook-user:url-password@backend.example.test{_SECRET_PATH}", ""),
        (f"http://backend.example.test{_SECRET_PATH}", None),
        (f"http://backend.example.test{_SECRET_PATH}", ""),
    ],
    ids=[
        "https-token",
        "https-upper-case",
        "https-url-password",
        "https-url-password-empty-token",
        "http-no-token",
        "http-empty-token",
    ],
)
def test_https_or_no_credential_is_not_warned(
    monkeypatch: pytest.MonkeyPatch, url: str, token: str | None
) -> None:
    assert _start_up_warnings(monkeypatch, url, token) == []


@pytest.mark.parametrize(
    "origin",
    [
        "http://127.0.0.1:8080",
        "http://[::1]:8080",
        "http://[::ffff:127.0.0.1]:8080",
        "http://localhost:8080",
    ],
    ids=["127.0.0.1", "::1", "ipv4-mapped", "localhost"],
)
@pytest.mark.parametrize("credential", ["token", "url-password"], ids=lambda credential: credential)
def test_plain_http_to_this_host_is_not_warned(
    monkeypatch: pytest.MonkeyPatch, origin: str, credential: str
) -> None:
    """A POST over the loopback interface never leaves the host."""
    url = f"{origin}{_SECRET_PATH}"
    token = _TOKEN
    if credential == "url-password":
        url = url.replace("http://", "http://hook-user:url-password@", 1)
        token = None

    assert _start_up_warnings(monkeypatch, url, token) == []


# --- the start-up check: the URL's credentials beside the token ---------------


@pytest.mark.parametrize("scheme", ["https", "http"])
@pytest.mark.parametrize(
    "userinfo",
    ["hook-user", "hook-user:", ":", "hook-user:url-password", ":url-password"],
    ids=[
        "user-only",
        "user-and-empty-password",
        "empty-user-and-password",
        "user-and-password",
        "password-only",
    ],
)
def test_a_url_with_a_user_name_or_a_password_and_the_token_does_not_start(
    monkeypatch: pytest.MonkeyPatch, userinfo: str, scheme: str
) -> None:
    """A URL with a user name or a password, beside the token, does not start.

    Aiohttp does not send a URL's user info beside the token's
    Authorization header, so every POST would fail.

    Mutation: refusing a password only, user-only, user-and-empty-password
    and empty-user-and-password start.
    """
    url = f"{scheme}://{userinfo}@backend.example.test{_SECRET_PATH}"

    with (
        capture_logs() as logs,
        pytest.raises(ValueError, match="OPAL_SCOPES_MISSING_SCOPE_WEBHOOK_URL") as refused,
    ):
        _start_up_warnings(monkeypatch, url, _TOKEN)

    message = str(refused.value)
    assert "OPAL_SCOPES_MISSING_SCOPE_WEBHOOK_URL" in message
    assert "OPAL_SCOPES_MISSING_SCOPE_WEBHOOK_TOKEN" in message
    assert "a user name or a password" in message
    assert f"({scheme}://backend.example.test)" in message
    for secret in (_TOKEN, "hook-user", "url-password", "path-secret-value"):
        assert secret not in message
    assert [line for line in logs.text if "WARNING" in line] == []


def _starts(monkeypatch: pytest.MonkeyPatch, url: str) -> bool:
    """Whether a scopes server starts with ``url`` and the token."""
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE_WEBHOOK_URL", url)
    try:
        missing_scope.validate_missing_scope_settings()
    except ValueError:
        return False
    return True


@pytest.mark.parametrize(
    "userinfo",
    [
        "",
        "@",
        "hook-user@",
        "hook-user:@",
        ":@",
        ":url-password@",
        "hook-user:url-password@",
    ],
    ids=[
        "none",
        "empty",
        "user-only",
        "user-and-empty-password",
        "empty-user-and-password",
        "password-only",
        "user-and-password",
    ],
)
@pytest.mark.asyncio
async def test_with_the_token_a_url_that_starts_is_posted(
    receiver: _Receiver, counted: _Counted, monkeypatch: pytest.MonkeyPatch, userinfo: str
) -> None:
    """With the token set, the start-up check refuses exactly the URLs aiohttp cannot post to.

    With the token set, the start-up check refuses exactly the URLs whose
    every POST aiohttp refuses ('Cannot combine AUTHORIZATION header with
    AUTH argument or credentials encoded in URL'), and no more: no URL starts
    and then posts nothing.

    Mutations: refusing a password only, user-only, user-and-empty-password
    and empty-user-and-password start, and their POSTs end in error;
    refusing any "@", empty is refused, yet its POST is sent.
    """
    url = receiver.url.replace("http://", f"http://{userinfo}", 1)

    starts = _starts(monkeypatch, url)
    async with _client() as client:
        await client.get("/scopes/ghost/policy")
        await _until(lambda: _outcomes(counted))

    if starts:
        assert _outcomes(counted) == ["sent"]
        assert receiver.posts[0]["authorization"] == f"Bearer {_TOKEN}"
    else:
        assert _outcomes(counted) == ["error"]
        assert receiver.posts == []
