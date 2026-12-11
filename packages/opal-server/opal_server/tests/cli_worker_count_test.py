"""`opal-server run` on the default engine, uvicorn, starts the worker count
OPAL_SERVER_WORKER_COUNT gives; unset, it leaves the count to uvicorn, which
starts one worker (or WEB_CONCURRENCY), as the configuration guide says.

uvicorn.run is replaced: it would start the server.
"""

import pytest
import uvicorn
from opal_server import cli
from opal_server.config import opal_server_config
from typer.testing import CliRunner


@pytest.fixture
def uvicorn_options(monkeypatch):
    started = []
    monkeypatch.setattr(
        uvicorn, "run", lambda app_path, **options: started.append(options)
    )
    return started


def _run_server() -> None:
    result = CliRunner().invoke(cli.app, ["run"])
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize("count", [1, 3])
def test_set_worker_count_starts_that_many_workers(monkeypatch, uvicorn_options, count):
    monkeypatch.setattr(opal_server_config, "SERVER_WORKER_COUNT", count)

    _run_server()

    (options,) = uvicorn_options
    assert options["workers"] == count


def test_unset_worker_count_leaves_uvicorns_default(monkeypatch, uvicorn_options):
    monkeypatch.setattr(opal_server_config, "SERVER_WORKER_COUNT", None)

    _run_server()

    (options,) = uvicorn_options
    assert options["workers"] is None
