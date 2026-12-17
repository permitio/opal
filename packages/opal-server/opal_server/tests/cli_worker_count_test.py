"""`opal-server run` with no --engine-type starts uvicorn, and says so.

On that engine it starts the worker count OPAL_SERVER_WORKER_COUNT gives; unset, it leaves the count
to uvicorn, which starts one worker (or WEB_CONCURRENCY), as the configuration guide says.

uvicorn.run and run_gunicorn are replaced: they would start the server.
"""

import pytest
import uvicorn
from opal_server import cli
from opal_server.config import opal_server_config
from typer.testing import CliRunner
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from click.testing import Result


@pytest.fixture
def uvicorn_options(monkeypatch: pytest.MonkeyPatch):
    started = []
    monkeypatch.setattr(uvicorn, "run", lambda app_path, **options: started.append(options))
    return started


@pytest.fixture(autouse=True)
def gunicorn_starts(monkeypatch: pytest.MonkeyPatch):
    """Replaced in every test, so that a run that picks gunicorn fails the
    test instead of starting a server.
    """
    started = []
    monkeypatch.setattr(cli, "run_gunicorn", lambda *args, **kwargs: started.append(args))
    return started


def _run_server() -> Result:
    result = CliRunner().invoke(cli.app, ["run"])
    assert result.exit_code == 0, result.output
    return result


def test_no_engine_type_starts_uvicorn(uvicorn_options, gunicorn_starts) -> None:
    result = _run_server()

    assert "-- Starting OPAL Server (with uvicorn) --" in result.output
    assert len(uvicorn_options) == 1
    assert gunicorn_starts == []


@pytest.mark.parametrize("count", [1, 3])
def test_set_worker_count_starts_that_many_workers(
    monkeypatch: pytest.MonkeyPatch, uvicorn_options, count
) -> None:
    monkeypatch.setattr(opal_server_config, "SERVER_WORKER_COUNT", count)

    _run_server()

    (options,) = uvicorn_options
    assert options["workers"] == count


def test_unset_worker_count_leaves_uvicorns_default(
    monkeypatch: pytest.MonkeyPatch, uvicorn_options
) -> None:
    monkeypatch.setattr(opal_server_config, "SERVER_WORKER_COUNT", None)

    _run_server()

    (options,) = uvicorn_options
    assert options["workers"] is None
