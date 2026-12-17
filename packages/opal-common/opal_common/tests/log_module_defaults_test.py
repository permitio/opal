"""A server or client whose startup fails logs why on the console.

This holds with the default log module lists.

uvicorn logs a failing startup's traceback, then ``Application startup
failed. Exiting.``, from ``uvicorn.lifespan.on``. ``configure_logs`` hands
the record to loguru under that module's name, and the module lists decide
whether the console shows it. Without these lines, all a gunicorn worker
whose startup raises shows is gunicorn's ``Worker failed to boot.`` uvicorn's
other lines, but for ``uvicorn.protocols.http``'s and ``uvicorn.server``'s,
stay filtered.
"""

import textwrap
from typing import cast

import pytest
from loguru import logger
from opal_common.config import opal_common_config
from opal_common.logging_utils.filter import ModuleFilter
from opal_common.tests.keyless_start import COLOUR, error_lines, keyless_env, run

REFUSAL = "Cannot start: the probe refuses to start"

#: An app whose startup raises, served as gunicorn's UvicornWorker serves
#: OPAL's app: a uvicorn ``Config`` without a log config of its own, and
#: ``configure_logs`` called as building an OpalServer or OpalClient calls it.
FAILING_STARTUP = textwrap.dedent(
    f"""
    from contextlib import asynccontextmanager

    import uvicorn
    from fastapi import FastAPI
    from opal_common.logger import configure_logs


    @asynccontextmanager
    async def lifespan(app):
        raise RuntimeError({REFUSAL!r})
        yield


    config = uvicorn.Config(FastAPI(lifespan=lifespan), log_config=None)
    configure_logs()
    uvicorn.Server(config).run()
    """
)


def _default_module_filter() -> ModuleFilter:
    entries = opal_common_config.entries
    # Both settings are lists of module names (confi.list), typed object on ConfiEntry.
    return ModuleFilter(
        exclude_list=cast("list[str]", entries["LOG_MODULE_EXCLUDE_LIST"].default),
        include_list=cast("list[str]", entries["LOG_MODULE_INCLUDE_LIST"].default),
    )


def _delivered(module_name: str) -> bool:
    """Whether a sink with the default module lists gets an ERROR record.

    The record is logged from ``module_name``.
    """
    records: list[str | None] = []
    sink_id = logger.add(
        lambda message: records.append(message.record["name"]),
        level="DEBUG",
        filter=_default_module_filter().filter,
    )
    try:
        logger.patch(lambda record: record.update(name=module_name)).error("probe")
    finally:
        logger.remove(sink_id)
    return records == [module_name]


@pytest.mark.parametrize(
    ("module_name", "delivered"),
    [
        ("uvicorn.lifespan.on", True),
        ("uvicorn.protocols.http.h11_impl", True),
        ("uvicorn.error", False),
        ("uvicorn.server", True),
        ("uvicorn.protocols.websockets.websockets_impl", False),
    ],
)
def test_the_default_lists_show_uvicorns_lifespan_http_and_server_lines_only(
    module_name: str, *, delivered: bool
) -> None:
    assert _delivered(module_name) is delivered


@pytest.fixture(scope="module")
def failed_startup_output(tmp_path_factory: pytest.TempPathFactory) -> str:
    result = run(["-c", FAILING_STARTUP], keyless_env(), tmp_path_factory.mktemp("startup"))
    output = COLOUR.sub("", result.stdout + result.stderr)
    assert result.returncode != 0, output
    return output


def test_a_failing_startup_logs_its_traceback(failed_startup_output: str) -> None:
    errors = error_lines(failed_startup_output)

    assert any("Traceback (most recent call last)" in line for line in errors), (
        failed_startup_output
    )
    assert REFUSAL in failed_startup_output
    assert any(line.endswith("Application startup failed. Exiting.") for line in errors), (
        failed_startup_output
    )


def test_uvicorns_server_lines_show(failed_startup_output: str) -> None:
    assert "Started server process" in failed_startup_output
