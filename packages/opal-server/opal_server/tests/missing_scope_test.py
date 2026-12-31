"""A request for the policy or data of a scope that is not stored.

OPAL_SCOPES_MISSING_SCOPE=default (the default) answers as before: the
default scope's policy, and an empty data config (or the redirect to
OPAL_DATA_CONFIG_SOURCES's external source). not_found answers 404 for
both, so a client whose scope record is gone keeps the policy and data
it has instead of switching to the default scope's. Either way the
request logs a WARNING and counts opal_server.scopes.missing_scope.
"""

import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any, cast

import pygit2
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.config import opal_common_config
from opal_common.monitoring import metrics
from opal_common.schemas.data import ServerDataSourceConfig
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import capture_records
from opal_common.tests.redaction_fixtures import capture_logs
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes import task as task_module
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.missing_scope import validate_missing_scope_settings
from opal_server.scopes.scope_repository import ScopeNotFoundError, ScopeRepository
from opal_server.server import OpalServer
from opal_server.tests.git_clone import fresh_fetcher_state
from opal_server.tests.scope_fakes import NO_PUBSUB_ENDPOINT, UNUSED_SCOPES_SERVICE
from opal_server.tests.scope_fakes import DisabledAuthenticator as _Authenticator
from opal_server.tests.scoped_topic_subscriptions_test import AUDIENCE, ISSUER, PRIVATE_KEY

# The default scope's bundle comes from a real clone, made by either backend.
_METRIC = "opal_server.scopes.missing_scope"

# Each metrics.increment call: the metric and its tags.
_Counted = list[tuple[str, dict[str, str] | None]]


class _Scopes:
    def __init__(self, scopes: Iterable[Scope] = ()) -> None:
        self.scopes = {s.scope_id: s for s in scopes}

    async def get(self, scope_id: str) -> Scope:
        if scope_id not in self.scopes:
            raise ScopeNotFoundError(scope_id)
        return self.scopes[scope_id]


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fresh_fetcher_state(monkeypatch)
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path / "base"))
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE_WEBHOOK_URL", None)
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE_WEBHOOK_TOKEN", None)
    # The global data sources, which a missing scope's clients never get.
    monkeypatch.setattr(
        opal_server_config,
        "DATA_CONFIG_SOURCES",
        ServerDataSourceConfig(
            config={"entries": [{"url": "http://global.example.test", "topics": ["policy_data"]}]}
        ),
    )


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> _Counted:
    calls: _Counted = []
    monkeypatch.setattr(
        metrics, "increment", lambda metric, tags=None: calls.append((metric, tags))
    )
    monkeypatch.setattr(metrics, "gauge", lambda *_a, **_k: None)
    monkeypatch.setattr(metrics, "event", lambda *_a, **_k: None)
    return calls


def _missing(counted: _Counted) -> list[dict[str, str] | None]:
    return [tags for metric, tags in counted if metric == _METRIC]


def _source(url: str) -> GitPolicyScopeSource:
    return GitPolicyScopeSource(source_type="git", url=url, branch="main", auth=NoAuthData())


async def _default_scope(tmp_path: Path) -> tuple[Scope, str]:
    """The default scope, whose clone of a local origin has landed, and the origin's head."""
    origin = pygit2.init_repository(str(tmp_path / "origin"), bare=True)
    signature = pygit2.Signature("opal-test", "opal-test@example.com")
    builder = origin.TreeBuilder()
    builder.insert(
        "policy.rego",
        origin.create_blob(b"package default_scope\n"),
        pygit2.enums.FileMode.BLOB,
    )
    head = str(
        origin.create_commit("refs/heads/main", signature, signature, "main", builder.write(), [])
    )
    origin.set_head("refs/heads/main")
    scope = Scope(scope_id="default", policy=_source(str(tmp_path / "origin")))
    fetcher = GitPolicyFetcher(tmp_path / "base", "default", scope.policy)
    await fetcher.fetch_and_notify_on_changes()
    return scope, head


def _client(scopes: _Scopes) -> AsyncClient:
    app = FastAPI()
    app.include_router(
        init_scope_router(
            cast(ScopeRepository, scopes),
            cast(JWTAuthenticator, _Authenticator()),
            NO_PUBSUB_ENDPOINT,
            UNUSED_SCOPES_SERVICE,
        ),
        prefix="/scopes",
    )
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://opal")


@pytest.mark.asyncio
async def test_by_default_a_missing_scope_gets_the_default_scope_s_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counted: _Counted
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE", "default")
    default, head = await _default_scope(tmp_path)

    async with _client(_Scopes([default])) as client:
        response = await client.get("/scopes/ghost/policy")

    assert response.status_code == 200
    assert response.json()["hash"] == head
    assert _missing(counted) == [{"route": "policy"}]


@pytest.mark.asyncio
async def test_not_found_never_serves_the_default_scope_s_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counted: _Counted
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE", "not_found")
    default, _ = await _default_scope(tmp_path)

    async with _client(_Scopes([default])) as client:
        response = await client.get("/scopes/ghost/policy")
        served = await client.get("/scopes/default/policy")

    assert response.status_code == 404
    assert response.json() == {"detail": "No such scope: ghost"}
    assert served.status_code == 200
    assert _missing(counted) == [{"route": "policy"}]


@pytest.mark.asyncio
async def test_by_default_with_no_default_scope_a_missing_scope_is_a_404(
    monkeypatch: pytest.MonkeyPatch, counted: _Counted
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE", "default")

    async with _client(_Scopes()) as client:
        response = await client.get("/scopes/ghost/policy")

    assert response.status_code == 404
    assert _missing(counted) == [{"route": "policy"}]


@pytest.mark.parametrize(
    ("mode", "status", "body"),
    [
        ("default", 200, {"entries": []}),
        ("not_found", 404, {"detail": "No such scope: ghost"}),
    ],
    ids=["default", "not_found"],
)
@pytest.mark.asyncio
async def test_a_missing_scope_s_data_config(
    monkeypatch: pytest.MonkeyPatch, counted: _Counted, mode: str, status: int, body: object
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE", mode)

    async with _client(_Scopes()) as client:
        response = await client.get("/scopes/ghost/data")

    assert response.status_code == status
    assert response.json() == body
    assert _missing(counted) == [{"route": "data"}]


@pytest.mark.parametrize(
    ("mode", "status"), [("default", 307), ("not_found", 404)], ids=["default", "not_found"]
)
@pytest.mark.asyncio
async def test_a_missing_scope_s_data_with_an_external_data_config_source(
    monkeypatch: pytest.MonkeyPatch, counted: _Counted, mode: str, status: int
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE", mode)
    monkeypatch.setattr(opal_server_config, "DATA_CONFIG_EXTERNAL_SOURCE_FETCH", False)
    monkeypatch.setattr(
        opal_server_config,
        "DATA_CONFIG_SOURCES",
        ServerDataSourceConfig(external_source_url="http://backend.example.test/data"),
    )

    async with _client(_Scopes()) as client:
        response = await client.get("/scopes/ghost/data")

    assert response.status_code == status
    if status == 307:
        assert response.headers["location"].startswith("http://backend.example.test/")
    assert _missing(counted) == [{"route": "data"}]


@pytest.mark.asyncio
async def test_the_openapi_schema_lists_the_data_route_s_307_and_502() -> None:
    async with _client(_Scopes()) as client:
        schema = (await client.get("/openapi.json")).json()

    responses = schema["paths"]["/scopes/{scope_id}/data"]["get"]["responses"]
    redirect = responses["307"]["description"]
    unavailable = responses["502"]["description"]
    for description in (redirect, unavailable):
        assert "not stored" in description
        assert "external_source_url" in description
    assert "OPAL_DATA_CONFIG_EXTERNAL_SOURCE_FETCH=false" in redirect
    assert "OPAL_HTTP_FETCHER_MAX_RESPONSE_BYTES" in unavailable


@pytest.mark.parametrize("mode", ["default", "not_found"])
@pytest.mark.parametrize(
    ("route", "says"),
    [
        (
            "policy",
            {"default": "returning default scope", "not_found": "returning 404"},
        ),
        (
            "data",
            {
                "default": "serving an empty data-source config",
                "not_found": "returning 404",
            },
        ),
    ],
)
@pytest.mark.asyncio
async def test_each_request_for_a_missing_scope_logs_a_warning(
    monkeypatch: pytest.MonkeyPatch,
    counted: _Counted,
    mode: str,
    route: str,
    says: dict[str, str],
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE", mode)

    with capture_logs() as logs:
        async with _client(_Scopes()) as client:
            await client.get(f"/scopes/ghost/{route}")
            await client.get(f"/scopes/ghost/{route}")

    warnings = [
        line
        for line in logs.text
        if "WARNING" in line and "Requested scope ghost not found" in line
    ]
    assert len(warnings) == 2
    assert all(says[mode] in line for line in warnings)
    assert len(_missing(counted)) == 2


@pytest.mark.asyncio
async def test_a_stored_scope_counts_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counted: _Counted
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE", "not_found")
    default, _ = await _default_scope(tmp_path)

    async with _client(_Scopes([default])) as client:
        assert (await client.get("/scopes/default/policy")).status_code == 200
        assert (await client.get("/scopes/default/data")).status_code == 200

    assert _missing(counted) == []


# --- the redirect with the caller's token, at start ------------------------------


@pytest.fixture
def redirecting(monkeypatch: pytest.MonkeyPatch) -> None:
    """The settings of a scopes server that redirects a missing scope's clients with their token."""
    monkeypatch.setattr("opal_server.server.configure_logs", lambda: None)
    monkeypatch.setattr(opal_server_config, "AUTH_PRIVATE_KEY", PRIVATE_KEY)
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", PRIVATE_KEY.public_key())
    monkeypatch.setattr(opal_common_config, "AUTH_DISABLED", False)
    monkeypatch.setattr(opal_common_config, "AUTH_JWT_AUDIENCE", AUDIENCE)
    monkeypatch.setattr(opal_common_config, "AUTH_JWT_ISSUER", ISSUER)
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "REDIS_URL", "redis://localhost:1")
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE", "default")
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE_DATA_NOT_FOUND", False)
    monkeypatch.setattr(opal_server_config, "DATA_CONFIG_EXTERNAL_SOURCE_FETCH", False)
    monkeypatch.setattr(
        opal_server_config,
        "DATA_CONFIG_SOURCES",
        ServerDataSourceConfig(external_source_url="https://reader:hunter2@backend.example.test"),
    )


def _redirect_warnings() -> list[str]:
    """The WARNING lines naming external_source_url of a server built from its settings."""
    with capture_records() as logs:
        OpalServer(
            init_policy_watcher=False,
            init_publisher=False,
            broadcaster_uri=None,
            enable_jwks_endpoint=False,
        )
    return [
        r["message"]
        for r in logs.deployed
        if r["level"].name == "WARNING" and "external_source_url" in r["message"]
    ]


@pytest.mark.usefixtures("redirecting")
def test_a_server_that_redirects_a_missing_scope_s_clients_warns_at_start() -> None:
    """Without the WARNING nothing tells the operator until a scope is missing."""
    [message] = _redirect_warnings()

    assert "with its token in the URL" in message
    for way_out in (
        "OPAL_SCOPES_MISSING_SCOPE_DATA_NOT_FOUND=true",
        "OPAL_SCOPES_MISSING_SCOPE=not_found",
        "OPAL_DATA_CONFIG_EXTERNAL_SOURCE_FETCH=true",
    ):
        assert way_out in message
    assert "hunter2" not in message


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("SCOPES_MISSING_SCOPE_DATA_NOT_FOUND", True),
        ("SCOPES_MISSING_SCOPE", "not_found"),
        ("DATA_CONFIG_EXTERNAL_SOURCE_FETCH", True),
        ("DATA_CONFIG_SOURCES", ServerDataSourceConfig(config={"entries": []})),
        ("SCOPES", False),
    ],
    ids=["data-404", "not-found", "server-fetches", "no-external-source", "no-scopes"],
)
@pytest.mark.usefixtures("redirecting")
def test_a_server_that_does_not_redirect_them_does_not_warn(
    monkeypatch: pytest.MonkeyPatch, setting: str, value: object
) -> None:
    monkeypatch.setattr(opal_server_config, setting, value)

    assert _redirect_warnings() == []


@pytest.mark.usefixtures("redirecting")
def test_with_authentication_off_there_is_no_token_to_warn_of(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(opal_server_config, "AUTH_PRIVATE_KEY", None)
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", None)
    monkeypatch.setattr(opal_common_config, "AUTH_DISABLED", True)

    assert _redirect_warnings() == []


# --- the settings, at start ----------------------------------------------------

#: A missing-scope setting a scopes server refuses, and the refusal.
_REFUSED_WEBHOOK_URL = "ftp://hooks.example.test/x"
_WEBHOOK_URL_REFUSAL = (
    "OPAL_SCOPES_MISSING_SCOPE_WEBHOOK_URL (ftp://hooks.example.test) is not an "
    "http:// or https:// URL with a host"
)


def _loaded_mode(monkeypatch: pytest.MonkeyPatch, raw: str) -> str:
    """OPAL_SCOPES_MISSING_SCOPE as the server reads it from ``raw``.

    The value read is made the setting of a scopes server.
    """
    monkeypatch.setenv("OPAL_SCOPES_MISSING_SCOPE", raw)
    mode = OpalServerConfig(prefix="OPAL_").SCOPES_MISSING_SCOPE
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE", mode)
    return mode


@pytest.mark.parametrize("raw", ["NOT_FOUND", " Not_Found\t"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("counted")
async def test_not_found_in_any_case_answers_a_missing_scope_s_policy_404(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    """Mutation: read as written, the mode is none of the two and the server refuses to start."""
    mode = _loaded_mode(monkeypatch, raw)
    validate_missing_scope_settings()
    default, _ = await _default_scope(tmp_path)

    async with _client(_Scopes([default])) as client:
        response = await client.get("/scopes/ghost/policy")

    assert mode == "not_found"
    assert response.status_code == 404


@pytest.mark.parametrize("raw", ["", "  "], ids=["empty", "spaces"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("counted")
async def test_an_empty_mode_serves_a_missing_scope_the_default_scope_s_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    mode = _loaded_mode(monkeypatch, raw)
    validate_missing_scope_settings()
    default, head = await _default_scope(tmp_path)

    async with _client(_Scopes([default])) as client:
        response = await client.get("/scopes/ghost/policy")

    assert mode == "default"
    assert response.status_code == 200
    assert response.json()["hash"] == head


@pytest.mark.parametrize("scopes", ["true", "false"], ids=["scopes", "no scopes"])
@pytest.mark.parametrize("raw", ["bogus", "404", "not found"])
def test_another_mode_stops_the_settings_load_naming_the_two(
    monkeypatch: pytest.MonkeyPatch, scopes: str, raw: str
) -> None:
    """Another mode stops the settings load with one line naming the variable, value and modes.

    One line, which names the variable, the value and the two modes, with OPAL_SCOPES on or off.
    """
    monkeypatch.setenv("OPAL_SCOPES", scopes)
    monkeypatch.setenv("OPAL_SCOPES_MISSING_SCOPE", raw)

    with pytest.raises(SystemExit) as stopped:
        OpalServerConfig(prefix="OPAL_")

    message = str(stopped.value)
    expected = f"OPAL_SCOPES_MISSING_SCOPE={raw!r} is not one of default, not_found"
    assert expected in message
    assert "\n" not in message


@pytest.mark.parametrize(
    "url",
    [
        "ftp://user:hunter2@backend.example.test/hooks/hunter2",
        "backend.example.test/missing?token=hunter2",
        "https:///missing?token=hunter2",
        "http://[::1/missing?token=hunter2",
        "http://backend.example.test:99999/missing?token=hunter2",
    ],
    ids=["ftp", "no-scheme", "no-host", "unparsable", "port-out-of-range"],
)
def test_a_webhook_url_that_is_not_http_stops_a_scopes_server(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE", "default")
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE_WEBHOOK_URL", url)

    with pytest.raises(ValueError, match="OPAL_SCOPES_MISSING_SCOPE_WEBHOOK_URL") as e:
        validate_missing_scope_settings()

    assert "hunter2" not in str(e.value)


def test_a_webhook_token_without_a_url_stops_a_scopes_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE", "default")
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE_WEBHOOK_TOKEN", "hunter2")

    with pytest.raises(ValueError, match="OPAL_SCOPES_MISSING_SCOPE_WEBHOOK_URL") as e:
        validate_missing_scope_settings()

    assert "hunter2" not in str(e.value)


@pytest.mark.parametrize("url", [None, ""], ids=["unset", "empty"])
def test_settings_a_scopes_server_takes(monkeypatch: pytest.MonkeyPatch, url: str | None) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE", "not_found")
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE_WEBHOOK_URL", url)
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE_WEBHOOK_TOKEN", None)

    validate_missing_scope_settings()


def test_the_settings_are_not_checked_with_scopes_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES", False)
    monkeypatch.setattr(
        opal_server_config, "SCOPES_MISSING_SCOPE_WEBHOOK_URL", _REFUSED_WEBHOOK_URL
    )

    validate_missing_scope_settings()


def test_the_server_refuses_to_start_on_a_refused_webhook_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(
        opal_server_config, "SCOPES_MISSING_SCOPE_WEBHOOK_URL", _REFUSED_WEBHOOK_URL
    )

    with pytest.raises(ValueError, match=re.escape(_WEBHOOK_URL_REFUSAL)):
        OpalServer(init_policy_watcher=False, broadcaster_uri=None, enable_jwks_endpoint=False)


@pytest.mark.usefixtures("preload_sandbox", "no_redis")
def test_the_preload_refuses_a_refused_webhook_url_before_any_clone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    synced: list[int] = []

    class _Service:
        def __init__(self, *a: Any, **k: Any) -> None:
            pass

        async def sync_scopes(self, *_a: Any, **_k: Any) -> None:
            synced.append(1)

    monkeypatch.setattr(task_module, "ScopesService", _Service)
    monkeypatch.setattr(task_module, "configure_server_metrics", lambda: None)
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(
        opal_server_config, "SCOPES_MISSING_SCOPE_WEBHOOK_URL", _REFUSED_WEBHOOK_URL
    )

    with pytest.raises(ValueError, match=re.escape(_WEBHOOK_URL_REFUSAL)):
        task_module.ScopesPolicyWatcherTask.preload_scopes()

    assert synced == []
