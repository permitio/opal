"""`opal-server run` with no --engine-type starts uvicorn, and says so.

On that engine it starts the worker count OPAL_SERVER_WORKER_COUNT gives; unset, it leaves the count
to uvicorn, which starts one worker (or WEB_CONCURRENCY), as the configuration guide says.

uvicorn.run and run_gunicorn are replaced: they would start the server.
"""

from typing import TYPE_CHECKING

import pytest
import uvicorn
from opal_server import cli
from opal_server.config import opal_server_config
from typer.testing import CliRunner

if TYPE_CHECKING:
    from typer.testing import Result


@pytest.fixture
def uvicorn_options(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    started: list[dict[str, object]] = []

    def _run(_app_path: str, **options: object) -> None:
        started.append(options)

    monkeypatch.setattr(uvicorn, "run", _run)
    return started


@pytest.fixture(autouse=True)
def gunicorn_starts(monkeypatch: pytest.MonkeyPatch) -> list[tuple[object, ...]]:
    """The arguments of each gunicorn start, which never starts a server.

    Replaced in every test, so that a run that picks gunicorn fails the
    test instead of starting a server.
    """
    started: list[tuple[object, ...]] = []

    def _run(*args: object, **_kwargs: object) -> None:
        started.append(args)

    monkeypatch.setattr(cli, "run_gunicorn", _run)
    return started


def _run_server() -> Result:
    result = CliRunner().invoke(cli.app, ["run"])
    assert result.exit_code == 0, result.output
    return result


def test_no_engine_type_starts_uvicorn(
    uvicorn_options: list[dict[str, object]], gunicorn_starts: list[tuple[object, ...]]
) -> None:
    result = _run_server()

    assert "-- Starting OPAL Server (with uvicorn) --" in result.output
    assert len(uvicorn_options) == 1
    assert gunicorn_starts == []


@pytest.mark.parametrize("count", [1, 3])
def test_set_worker_count_starts_that_many_workers(
    monkeypatch: pytest.MonkeyPatch, uvicorn_options: list[dict[str, object]], count: int
) -> None:
    monkeypatch.setattr(opal_server_config, "SERVER_WORKER_COUNT", count)

    _run_server()

    (options,) = uvicorn_options
    assert options["workers"] == count


def test_unset_worker_count_leaves_uvicorns_default(
    monkeypatch: pytest.MonkeyPatch, uvicorn_options: list[dict[str, object]]
) -> None:
    monkeypatch.setattr(opal_server_config, "SERVER_WORKER_COUNT", None)

    _run_server()

    (options,) = uvicorn_options
    assert options["workers"] is None
