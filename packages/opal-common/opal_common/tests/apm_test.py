"""Tests for opal_common.monitoring.apm against the installed ddtrace.

Nothing else in the suite runs this module: APM is off unless
OPAL_ENABLE_DATADOG_APM is set, so a ddtrace major bump that removed an
API OPAL calls would pass every other test. These tests call it.
"""

import os
import subprocess
import sys
import textwrap

import pytest
from ddtrace.trace import Span
from opal_common.monitoring.apm import (
    LEGACY_WEBSOCKET_ENV,
    WEBSOCKET_MESSAGES_ENV,
    DropRootPathTraces,
)


def _root(**tags: str) -> Span:
    span = Span("request", parent_id=None)
    for key, value in tags.items():
        span.set_tag(key, value)
    return span


def _child(root: Span) -> Span:
    return Span("child", trace_id=root.trace_id, parent_id=root.span_id)


@pytest.mark.parametrize(
    ("tags", "dropped"),
    [
        ({"http.route": "/"}, True),
        ({"http.route": "/data/config"}, False),
        ({"http.url": "http://opal:7002/"}, True),
        ({"http.url": "http://opal:7002/healthcheck"}, False),
        # The rule is the URL's path, not its last character, and a query does not change it.
        ({"http.url": "http://opal:7002/data/"}, False),
        ({"http.url": "http://opal:7002/?x=1"}, True),
        # urlparse raises ValueError on this; the filter fails open and keeps the trace.
        ({"http.url": "http://[::1"}, False),
        ({}, False),
    ],
)
def test_drop_root_path_traces(tags: dict[str, str], *, dropped: bool) -> None:
    root = _root(**tags)
    trace = [root, _child(root)]
    result = DropRootPathTraces().process_trace(trace)
    assert (result is None) == dropped
    if not dropped:
        assert result == trace


def test_trace_without_a_root_is_kept() -> None:
    orphan = Span("orphan", parent_id=12345)
    orphan.set_tag("http.route", "/")
    assert DropRootPathTraces().process_trace([orphan]) == [orphan]


# The child's environment. Tracing stays on, as in a deployment with APM: with
# DD_TRACE_ENABLED=false, `import ddtrace.auto` leaves FastAPI unpatched, which hides what
# ddtrace-run does. There is no agent here, so the agent URL points at a closed local port; a
# flush fails there and nothing leaves the host. Telemetry and remote config, which have their own
# endpoints, are off.
_CHILD_ENV = {
    "DD_TRACE_AGENT_URL": "http://127.0.0.1:9",
    "DD_INSTRUMENTATION_TELEMETRY_ENABLED": "false",
    "DD_REMOTE_CONFIGURATION_ENABLED": "false",
}

# Records what DropRootPathTraces saw: one (root span's route, every span name, dropped?) per trace.
_SPY = """
from opal_common.monitoring import apm
seen = []
_process = apm.DropRootPathTraces.process_trace
def _spy(self, trace):
    result = _process(self, trace)
    root = next((s for s in trace if s.parent_id is None), None)
    seen.append(
        (root.get_tag("http.route") if root else None, [s.name for s in trace], result is None)
    )
    return result
apm.DropRootPathTraces.process_trace = _spy
"""


def _run_child(
    code: str, operator_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    dropped = (WEBSOCKET_MESSAGES_ENV, LEGACY_WEBSOCKET_ENV, "DD_TRACE_ENABLED")
    env = {k: v for k, v in os.environ.items() if k not in dropped}
    env.update(_CHILD_ENV)
    # The parent's import path, so the child tests this checkout's opal_common even where it is
    # not installed (or an older copy is).
    env["PYTHONPATH"] = os.pathsep.join(sys.path)
    env.update(operator_env or {})
    return subprocess.run(
        [sys.executable, "-c", code],
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_configure_apm_runs_on_installed_ddtrace() -> None:
    """configure_apm patches integrations process-wide, so it runs in a child interpreter.

    The child serves requests through a FastAPI app built after
    configure_apm, so the patched integration code runs, and checks
    that DropRootPathTraces really ran on those traces (dropping `/`,
    keeping `/healthcheck`). It also fails on an exception, on any
    DDTraceDeprecationWarning (ddtrace warns with a stacklevel, so the
    filename is the caller's), or if an integration configure_apm
    enables was not patched: fastapi, aiohttp, loguru, and redis and
    asyncpg where installed (the opal-server legs).
    """
    # Recording starts before _SPY imports apm (and with it ddtrace), so a deprecated name that
    # apm imports at module level fails the test too.
    record_warnings = textwrap.dedent(
        """
        import importlib, importlib.util, warnings
        warnings.simplefilter("always")
        caught = []
        warnings.showwarning = lambda *args: caught.append(warnings.WarningMessage(*args))
        """
    )
    check = textwrap.dedent(
        """
        from opal_common.monitoring.apm import configure_apm, fix_ddtrace_logging
        configure_apm(True, "opal-apm-test")
        fix_ddtrace_logging()
        import aiohttp  # imported after patch(), so the aiohttp integration is applied too
        import fastapi
        import loguru
        from fastapi.testclient import TestClient
        app = fastapi.FastAPI()
        app.get("/")(lambda: {"ok": True})
        app.get("/healthcheck")(lambda: {"ok": True})
        client = TestClient(app)
        assert client.get("/").status_code == 200
        assert client.get("/healthcheck").status_code == 200
        others = [
            importlib.import_module(n) for n in ("redis", "asyncpg") if importlib.util.find_spec(n)
        ]
        for module in (fastapi, aiohttp, loguru, *others):
            assert getattr(module, "_datadog_patch", False), f"{module.__name__} was not patched"
        routes = [(route, dropped) for route, _, dropped in seen]
        assert routes == [("/", True), ("/healthcheck", False)], seen
        from ddtrace import DDTraceDeprecationWarning
        ours = [str(w.message) for w in caught if issubclass(w.category, DDTraceDeprecationWarning)]
        assert not ours, ours
        """
    )
    result = _run_child(record_warnings + _SPY + check)
    assert result.returncode == 0, result.stderr


# Prints what configure_apm left behind: whether the tracer is on, whether FastAPI is patched, and
# whether a request was traced.
_REPORT = """
from opal_common.monitoring.apm import configure_apm
configure_apm(True, "opal-apm-test")
import fastapi
from ddtrace.trace import tracer
from fastapi.testclient import TestClient
app = fastapi.FastAPI()
app.get("/healthcheck")(lambda: {"ok": True})
assert TestClient(app).get("/healthcheck").status_code == 200
print(tracer.enabled, bool(getattr(fastapi, "_datadog_patch", False)), bool(seen))
"""


@pytest.mark.parametrize("prelude", ["", "import ddtrace.auto\n"], ids=["patch", "ddtrace-run"])
@pytest.mark.parametrize(
    ("operator_env", "on"),
    [
        ({"DD_TRACE_ENABLED": "false"}, False),
        ({"DD_TRACE_ENABLED": "0"}, False),
        # OpenTelemetry's name for the same switch, which ddtrace reads too.
        ({"OTEL_TRACES_EXPORTER": "none"}, False),
        ({"DD_TRACE_ENABLED": "true"}, True),
        ({}, True),
    ],
    ids=["false", "zero", "otel-none", "true", "unset"],
)
def test_ddtrace_s_own_switch_turns_tracing_off(
    prelude: str, operator_env: dict[str, str], *, on: bool
) -> None:
    """With DD_TRACE_ENABLED=false, OPAL_ENABLE_DATADOG_APM makes no traces.

    Mutation: without the check in configure_apm, tracer.configure turns the
    tracer on again, FastAPI is patched, and the request is traced.
    """
    result = _run_child(prelude + _SPY + _REPORT, operator_env)

    assert result.returncode == 0, result.stderr
    enabled, patched, traced = result.stdout.strip().splitlines()[-1].split()
    assert (enabled, traced) == (str(on), str(on))
    if not prelude:  # ddtrace-run patches by itself, whatever OPAL does
        assert patched == str(on)
    assert ("Datadog APM is off" in result.stderr) != on


def test_a_tracer_that_serves_only_a_security_product_is_still_set_up() -> None:
    """DD_APM_TRACING_ENABLED=false with a security product on is not "off".

    That tracer reads as not enabled too, but the product reads its spans, so
    the integrations are needed.

    Mutation: returning whenever the tracer is not enabled leaves FastAPI
    unpatched.
    """
    result = _run_child(
        textwrap.dedent(
            """
            from ddtrace.trace import tracer
            from opal_common.monitoring.apm import configure_apm
            assert not tracer.enabled, "not the case under test"
            configure_apm(True, "opal-apm-test")
            import fastapi
            assert getattr(fastapi, "_datadog_patch", False)
            """
        ),
        {"DD_APM_TRACING_ENABLED": "false", "DD_APPSEC_SCA_ENABLED": "true"},
    )
    assert result.returncode == 0, result.stderr
    assert "Datadog APM is off" not in result.stderr


# One websocket app per integration config configure_apm sets: FastAPI reads config.fastapi,
# Starlette config.starlette, a bare ASGI app wrapped in TraceMiddleware config.asgi.
_WS_APPS = {
    "fastapi": """
import fastapi
app = fastapi.FastAPI()

@app.websocket("/ws")
async def ws(websocket: fastapi.WebSocket):
    await websocket.accept()
    for _ in range(3):
        await websocket.send_text(await websocket.receive_text())
    await websocket.close()
""",
    "starlette": """
from starlette.applications import Starlette
from starlette.routing import WebSocketRoute

async def ws(websocket):
    await websocket.accept()
    for _ in range(3):
        await websocket.send_text(await websocket.receive_text())
    await websocket.close()

app = Starlette(routes=[WebSocketRoute("/ws", ws)])
""",
    "asgi": """
from ddtrace.contrib.asgi import TraceMiddleware

async def bare(scope, receive, send):
    await receive()  # websocket.connect
    await send({"type": "websocket.accept"})
    for _ in range(3):
        message = await receive()
        await send({"type": "websocket.send", "text": message["text"]})
    await send({"type": "websocket.close", "code": 1000})

app = TraceMiddleware(bare)
""",
}
# What the operator set: (environment, whether they asked for message tracing).
_OPERATOR = {
    "unset": ({}, False),
    "new-true": ({WEBSOCKET_MESSAGES_ENV: "true"}, True),
    "new-false": ({WEBSOCKET_MESSAGES_ENV: "false"}, False),
    "legacy-true": ({LEGACY_WEBSOCKET_ENV: "true"}, True),
}


@pytest.mark.parametrize("operator", sorted(_OPERATOR))
@pytest.mark.parametrize("app_kind", sorted(_WS_APPS))
@pytest.mark.parametrize(
    "prelude",
    [
        "",
        "import ddtrace.auto",
        # opal-server's order: fastapi (and so the integrations) imported at module level,
        # configure_apm called later from OpalServer.__init__.
        (
            "import ddtrace.auto\n"
            "import fastapi, starlette.applications, starlette.routing, ddtrace.contrib.asgi"
        ),
    ],
    ids=["patch", "ddtrace-run", "ddtrace-run-imported-first"],
)
def test_websocket_message_tracing_keeps_the_3x_default(
    prelude: str, app_kind: str, operator: str
) -> None:
    """Ddtrace 4 traces every websocket message by default; OPAL's pub/sub runs over websockets.

    configure_apm keeps ddtrace 3's default (off) unless the operator
    set DD_TRACE_WEBSOCKET_MESSAGES_ENABLED or the older
    DD_ASGI_TRACE_WEBSOCKET, and then leaves their choice alone. Checked
    by the websocket.* spans that reach the trace processor for a real
    session, for each integration config it sets, with configure_apm
    patching and under ddtrace-run (`import ddtrace.auto`), also with the
    integrations imported before configure_apm, as opal-server does. A plain
    Starlette app is instrumented only under ddtrace-run: configure_apm
    patches fastapi, not starlette.
    """
    operator_env, wants_tracing = _OPERATOR[operator]
    instrumented = app_kind != "starlette" or prelude != ""
    code = (
        prelude
        + "\n"
        + _SPY
        + "\nfrom opal_common.monitoring.apm import configure_apm\n"
        + 'configure_apm(True, "opal-apm-test")\n'
        + _WS_APPS[app_kind]
        + textwrap.dedent(
            """
            from starlette.testclient import TestClient
            with TestClient(app).websocket_connect("/ws") as conn:
                for i in range(3):
                    conn.send_text(str(i))
                    assert conn.receive_text() == str(i)
            names = [name for _, trace_names, _ in seen for name in trace_names]
            print(sum(name.startswith("websocket.") for name in names))
            """
        )
    )
    result = _run_child(code, operator_env)
    assert result.returncode == 0, result.stderr
    message_spans = int(result.stdout.strip().splitlines()[-1])
    expected = wants_tracing and instrumented
    assert (message_spans > 0) == expected, f"{message_spans} websocket.* spans"
