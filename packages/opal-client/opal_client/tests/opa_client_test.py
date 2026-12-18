import asyncio
import functools
import json
import random
from typing import TYPE_CHECKING, TypedDict

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from fastapi import Response, status
from opal_client.policy_store.cedar_client import CedarClient
from opal_client.policy_store.opa_client import (
    OpaClient,
    proxy_response_unless_invalid,
    should_ignore_path,
)
from opal_client.policy_store.schemas import PolicyStoreAuth
from opal_common.tests.redaction_fixtures import capture_logs
from tenacity import RetryError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable
    from pathlib import Path

TEST_CA_CERT = """-----BEGIN CERTIFICATE-----
MIIBdjCCAR2gAwIBAgIUaQ/M1qL0GzsTMChEAJsLLFgz7a4wCgYIKoZIzj0EAwIw
EDEOMAwGA1UEAwwFbXktY2EwIBcNMjMwNTE1MDkzMDI2WhgPMjg0NDA5MjcwOTMw
MjZaMBAxDjAMBgNVBAMMBW15LWNhMFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAE
NKA1Q8QEl9/jA1/e4EZmrJpX3qprKOQ26H6aoFkqLF4UN43R/hG+sLnqlxWK5Eis
iqm4AY7UIUMbL+UmzccXt6NTMFEwHQYDVR0OBBYEFHLLeNFR/WQCn/t7gDa8jC/A
UHmAMB8GA1UdIwQYMBaAFHLLeNFR/WQCn/t7gDa8jC/AUHmAMA8GA1UdEwEB/wQF
MAMBAf8wCgYIKoZIzj0EAwIDRwAwRAIgNAP8VQsRoEeiUzLUr3I3+AiRWesnLnPg
okEOHA1r6hQCIH4jaSUrDN51u9uTvYw0UPmGk5TqaBtWpEuzgCKzOjy+
-----END CERTIFICATE-----"""


def test_constructor_should_panic_tls_configured_without_all_parts() -> None:
    with pytest.raises(Exception, match="required variables for tls are not set"):
        OpaClient(
            "http://example.com",
            opa_auth_token=None,
            auth_type=PolicyStoreAuth.TLS,
            oauth_client_id=None,
            oauth_client_secret=None,
            oauth_server=None,
            data_updater_enabled=False,
            tls_client_cert=None,
            tls_client_key=None,
            tls_ca=None,
        )


def test_constructor_should_set_up_ca_certificate_even_without_tls_auth_type(
    tmp_path: Path,
) -> None:
    ca_path = tmp_path / "ca.pem"
    ca_path.write_text(TEST_CA_CERT)

    c = OpaClient(
        "http://example.com",
        opa_auth_token=None,
        auth_type=PolicyStoreAuth.NONE,
        oauth_client_id=None,
        oauth_client_secret=None,
        oauth_server=None,
        data_updater_enabled=False,
        tls_client_cert=None,
        tls_client_key=None,
        tls_ca=str(ca_path),
    )
    assert c._custom_ssl_context is not None
    certs = c._custom_ssl_context.get_ca_certs(binary_form=False)
    assert len(certs) == 1


@pytest.mark.asyncio
async def test_attempt_operations_with_postponed_failure_retry() -> None:
    class OrderStrictOps:
        def __init__(self, *, loadable: bool = True) -> None:
            self._random = random.SystemRandom()
            self.next_allowed_module = 0
            self.badly_ordered_bundle = list(range(self._random.randint(5, 25)))

            if not loadable:
                # Remove a random module from the bundle, so dependent modules won't be able
                # to ever load
                self.badly_ordered_bundle.pop(
                    self._random.randint(0, len(self.badly_ordered_bundle) - 2)
                )

            self._random.shuffle(self.badly_ordered_bundle)

        async def _policy_op(self, module: int) -> Response:
            if self.next_allowed_module == module:
                self.next_allowed_module += 1
                return Response(status_code=status.HTTP_200_OK)
            return Response(
                status_code=self._random.choice(
                    [status.HTTP_400_BAD_REQUEST, status.HTTP_404_NOT_FOUND]
                ),
                content=(
                    f"Module {module} is in bad order, can't load before {self.next_allowed_module}"
                ),
            )

        def get_badly_ordered_ops(self) -> list[Callable[[], Awaitable[Response]]]:
            return [
                functools.partial(self._policy_op, module) for module in self.badly_ordered_bundle
            ]

    order_strict_ops = OrderStrictOps()

    # Shouldn't raise
    await OpaClient._attempt_operations_with_postponed_failure_retry(
        order_strict_ops.get_badly_ordered_ops()
    )

    order_strict_ops = OrderStrictOps(loadable=False)

    # Should raise, can't complete all operations
    with pytest.raises(RuntimeError):
        await OpaClient._attempt_operations_with_postponed_failure_retry(
            order_strict_ops.get_badly_ordered_ops()
        )


@pytest.mark.parametrize(
    ("ignore_paths", "expected"),
    [
        pytest.param([], [False, False, False, False], id="nothing"),
        pytest.param(["/"], [True, True, True, True], id="root"),
        pytest.param(["/**"], [True, True, True, True], id="root-and-contents"),
        pytest.param(["myFolder"], [True, False, False, False], id="folder-only"),
        pytest.param(["myFolder/**"], [True, True, False, False], id="folder-and-contents"),
        pytest.param(["!myFolder/**"], [False, False, False, False], id="negated-path-only"),
        pytest.param(["/", "!myFolder"], [False, True, True, True], id="root-but-a-folder"),
        pytest.param(
            ["/", "!myFolder/**"],
            [False, False, True, True],
            id="root-but-a-folder-and-contents",
        ),
    ],
)
def test_should_ignore_path(ignore_paths: list[str], expected: list[bool]) -> None:
    paths = ["myFolder", "myFolder/file.txt", "otherFolder", "otherFolder/file.txt"]

    assert [should_ignore_path(path, ignore_paths) for path in paths] == expected


@pytest.mark.parametrize(
    ("ignore_paths", "expected"),
    [
        pytest.param(
            ["myFolder/**", "!myFolder/subFolder/**"],
            [True, False, False, True, True, False, False],
            id="negated-subfolder",
        ),
        pytest.param(
            ["/", "myFolder/**", "!myFolder/subFolder/**"],
            [True, False, False, True, True, True, True],
            id="root-and-negated-subfolder",
        ),
        pytest.param(
            ["!myFolder/**", "myFolder/subFolder/**"],
            [False, False, False, False, False, False, False],
            id="subfolder-of-negated-folder",
        ),
        pytest.param(
            ["/", "!myFolder/**", "myFolder/subFolder/**"],
            [False, False, False, False, False, True, True],
            id="root-and-subfolder-of-negated-folder",
        ),
    ],
)
def test_negated_path_wins_over_the_paths_to_ignore(
    ignore_paths: list[str], expected: list[bool]
) -> None:
    paths = [
        "myFolder/file.txt",
        "myFolder/subFolder",
        "myFolder/subFolder/file.txt",
        "myFolder/anotherSubFolder",
        "myFolder/anotherSubFolder/file.txt",
        "otherFolder",
        "otherFolder/file.txt",
    ]

    assert [should_ignore_path(path, ignore_paths) for path in paths] == expected


CEDAR_AGENT_422_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <title>422 Unprocessable Entity</title>
</head>
<body align="center">
    <h1>422: Unprocessable Entity</h1>
    <p>The request was well-formed but was unable to be followed due to semantic errors.</p>
</body>
</html>
"""

PROXY_502_PAGE = """<html>
<head><title>502 Bad Gateway</title></head>
<body>
<center><h1>502 Bad Gateway</h1></center>
</body>
</html>
"""


class _Reply(TypedDict, total=False):
    status: int
    text: str
    body: bytes
    content_type: str


class PolicyStoreStandIn:
    """Answers every request with one reply.

    It does so as a policy store, or a proxy in front of one, would.
    """

    def __init__(self) -> None:
        self.reply: _Reply = {"status": 200, "text": "{}", "content_type": "application/json"}
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", self._answer)
        self.server = TestServer(app)

    async def _answer(self, _request: web.Request) -> web.Response:
        return web.Response(**self.reply)

    @property
    def url(self) -> str:
        return str(self.server.make_url("")).rstrip("/")


@pytest_asyncio.fixture
async def store() -> AsyncIterator[PolicyStoreStandIn]:
    stand_in = PolicyStoreStandIn()
    await stand_in.server.start_server()
    try:
        yield stand_in
    finally:
        await stand_in.server.close()


async def _proxy(
    store: PolicyStoreStandIn,
    status_code: int,
    body: str | bytes,
    content_type: str,
    accepted: tuple[int, ...] = (200,),
) -> Response:
    """Has the store answer ``body``, and proxies its reply.

    ``body`` as text is sent as UTF-8 and says so; as bytes, as they are, with no charset.
    """
    if isinstance(body, bytes):
        store.reply = {"status": status_code, "content_type": content_type, "body": body}
    else:
        store.reply = {"status": status_code, "content_type": content_type, "text": body}
    async with aiohttp.ClientSession() as session, session.get(store.url) as raw_response:
        return await proxy_response_unless_invalid(raw_response, list(accepted))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "body", "content_type", "start"),
    [
        (
            422,
            CEDAR_AGENT_422_PAGE,
            "text/html",
            "<title>422 Unprocessable Entity</title>",
        ),
        (
            502,
            PROXY_502_PAGE,
            "text/html",
            "<html> <head><title>502 Bad Gateway</title>",
        ),
        (500, "upstream failed\n", "application/json", "error: upstream failed"),
        (
            502,
            "<h1>502 Passerelle erron\u00e9e</h1>".encode("latin-1"),
            "text/html",
            "<h1>502 Passerelle erron\ufffde</h1>",
        ),
    ],
    ids=["cedar-agent-422", "proxy-502-page", "json-type-not-json", "not-utf-8"],
)
async def test_error_reply_that_is_not_json_raises_with_its_status_and_start(
    store: PolicyStoreStandIn, status_code: int, body: str | bytes, content_type: str, start: str
) -> None:
    with pytest.raises(ValueError, match=f"unexpected status code: {status_code},") as raised:
        await _proxy(store, status_code, body, content_type)

    message = str(raised.value)
    assert f"unexpected status code: {status_code}," in message
    assert start in message


@pytest.mark.asyncio
async def test_json_error_reply_keeps_its_message(store: PolicyStoreStandIn) -> None:
    error = {"code": "invalid_parameter", "message": "error(s) occurred"}
    with pytest.raises(ValueError, match="unexpected status code: 400,") as raised:
        await _proxy(store, 400, json.dumps(error), "application/json")

    assert str(raised.value) == (
        "Policy store: unexpected status code: 400, error: "
        "{'code': 'invalid_parameter', 'message': 'error(s) occurred'}"
    )


@pytest.mark.asyncio
async def test_accepted_status_returns_the_reply_as_is(store: PolicyStoreStandIn) -> None:
    response = await _proxy(store, 400, "<p>bad policy</p>", "text/html", (200, 400))

    assert response.status_code == 400
    assert response.body == b"<p>bad policy</p>"


@pytest.mark.asyncio
async def test_error_reply_excerpt_is_bounded(store: PolicyStoreStandIn) -> None:
    body = "<p>" + "x" * 10_000 + "</p>"
    with pytest.raises(ValueError, match="unexpected status code: 502,") as raised:
        await _proxy(store, 502, body, "text/html")

    message = str(raised.value)
    assert "error: <p>xxx" in message
    assert message.endswith("...")
    assert len(message) < 500


@pytest.mark.asyncio
async def test_error_reply_excerpt_masks_an_echoed_credential(store: PolicyStoreStandIn) -> None:
    page = "<h1>502 Bad Gateway</h1><pre>Authorization: Bearer FAKE-KEY-123</pre>"
    with pytest.raises(ValueError, match="unexpected status code: 502,") as raised:
        await _proxy(store, 502, page, "text/html")

    message = str(raised.value)
    assert "<h1>502 Bad Gateway</h1>" in message
    assert "FAKE-KEY-123" not in message


@pytest.mark.asyncio
async def test_cedar_data_update_error_reply_is_not_logged_as_connection_error(
    store: PolicyStoreStandIn, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_sleep = asyncio.sleep

    async def no_wait(_delay: float, *_args: object, **_kwargs: object) -> None:
        await real_sleep(0)

    # the client retries with a module-level config fixed at import; skip its waits
    monkeypatch.setattr(asyncio, "sleep", no_wait)
    store.reply = {"status": 422, "text": CEDAR_AGENT_422_PAGE, "content_type": "text/html"}
    client = CedarClient(store.url)

    with capture_logs() as logs, pytest.raises(RetryError) as raised:
        await client.set_policy_data([{"uid": {"type": "User", "id": "a"}}])

    error = raised.value.last_attempt.exception()
    assert isinstance(error, ValueError)
    assert str(error).startswith("Policy store: unexpected status code: 422,")
    assert "<title>422 Unprocessable Entity</title>" in str(error)
    assert "Cedar Agent connection error" not in logs.combined
