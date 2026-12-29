"""`opal-server run` with no --engine-type starts uvicorn, and says so.

On that engine it starts the worker count OPAL_SERVER_WORKER_COUNT gives; unset, it starts one
worker (or WEB_CONCURRENCY), as the configuration guide says.

run_uvicorn and run_gunicorn are replaced: they would start the server.
"""

import os
from pathlib import Path

import pytest
from opal_common.corn_utils import calc_default_number_of_workers
from opal_common.tests.keyless_start import keyless_env, run
from opal_server import cli
from opal_server.config import opal_server_config
from typer.testing import CliRunner, Result


@pytest.fixture
def uvicorn_workers(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The worker count of each uvicorn start, which never starts a server."""
    started: list[int] = []

    def _run(_app_path: str, workers: int, **_options: object) -> None:
        started.append(workers)

    monkeypatch.setattr(cli, "run_uvicorn", _run)
    # run sets it: put back after the test.
    monkeypatch.setenv("UVICORN_NUM_WORKERS", "7")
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
    uvicorn_workers: list[int], gunicorn_starts: list[tuple[object, ...]]
) -> None:
    result = _run_server()

    assert "-- Starting OPAL Server (with uvicorn) --" in result.output
    assert len(uvicorn_workers) == 1
    assert gunicorn_starts == []


def test_an_unknown_engine_type_is_refused(
    uvicorn_workers: list[int], gunicorn_starts: list[tuple[object, ...]]
) -> None:
    """Mutation: any name but gunicorn's, such as a misspelled one, started uvicorn."""
    result = CliRunner().invoke(cli.app, ["run", "--engine-type", "gunicron"])

    assert result.exit_code == 2, result.output
    assert "gunicron" in result.stderr
    assert uvicorn_workers == []
    assert gunicorn_starts == []


@pytest.mark.parametrize("count", [1, 3])
def test_set_worker_count_starts_that_many_workers(
    monkeypatch: pytest.MonkeyPatch, uvicorn_workers: list[int], count: int
) -> None:
    """The statistics divide the workers they know by UVICORN_NUM_WORKERS to count the servers."""
    monkeypatch.setattr(opal_server_config, "SERVER_WORKER_COUNT", count)

    _run_server()

    assert uvicorn_workers == [count]
    assert os.environ["UVICORN_NUM_WORKERS"] == str(count)


_PRINT_TOKEN = """
import os
from opal_server import cli

cli.run_uvicorn = lambda *_args, **_kwargs: print(os.environ.get("OPAL_AUTH_MASTER_TOKEN"))
cli.cli()
"""


@pytest.mark.parametrize(("count", "token"), [("1", "None"), ("2", "master-token-option")])
def test_the_options_are_in_the_environment_only_for_workers_that_read_them_there(
    tmp_path: Path, count: str, token: str
) -> None:
    """Uvicorn runs one worker in the command's process, which has the options."""
    options = ["--auth-master-token", "master-token-option", "--server-worker-count", count]
    env = keyless_env(OPAL_AUTH_DISABLED="true", OPAL_REPO_WATCHER_ENABLED="false")

    result = run(["-c", _PRINT_TOKEN, *options, "run"], env, tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[-1] == token


_GUNICORN_WORKERS = """
import os

import gunicorn.app.base
from opal_server import cli, server

made = []

class Server(server.OpalServer):
    def __init__(self, **options):
        super().__init__(**options)
        made.append(self)

class Arbiter:
    def __init__(self, app):
        self.app = app

    def run(self):
        for _ in range(2):
            worker = os.fork()
            if worker == 0:
                self.app.wsgi()
                (own,) = made
                statistics = own.opal_statistics
                ids = [own.pubsub.broadcaster._id, *statistics.state.servers]
                print(*ids, statistics._workers_count, flush=True)
                os._exit(0)
            assert os.waitpid(worker, 0)[1] == 0

server.OpalServer = Server
gunicorn.app.base.Arbiter = Arbiter
cli.cli()
"""


@pytest.mark.parametrize(
    ("options", "count"),
    [(["--server-worker-count", "2"], 2), ([], calc_default_number_of_workers())],
    ids=["set", "default"],
)
def test_each_gunicorn_worker_has_ids_of_its_own(
    tmp_path: Path, options: list[str], count: int
) -> None:
    """A worker drops the broadcasts that carry its own id, and such statistics messages.

    The arbiter is replaced by one that forks two workers as gunicorn's does, and serves nothing.

    Mutation: with an app made before the fork, the two had the same ids, and each dropped the
    other's updates.
    """
    env = keyless_env(
        OPAL_AUTH_DISABLED="true",
        OPAL_REPO_WATCHER_ENABLED="false",
        OPAL_STATISTICS_ENABLED="true",
        OPAL_BROADCAST_URI="redis://127.0.0.1:1",
    )
    command = [*options, "run", "--engine-type", "gunicorn"]

    result = run(["-c", _GUNICORN_WORKERS, *command], env, tmp_path)

    assert result.returncode == 0, result.stderr
    workers = [line.split() for line in result.stdout.splitlines()[-2:]]
    broadcaster_ids, statistics_ids, counts = zip(*workers, strict=True)
    assert len(set(broadcaster_ids)) == 2
    assert len(set(statistics_ids)) == 2
    assert counts == (str(count), str(count))


@pytest.mark.parametrize(("web_concurrency", "count"), [(None, 1), ("3", 3)])
def test_unset_worker_count_starts_uvicorns_default(
    monkeypatch: pytest.MonkeyPatch,
    uvicorn_workers: list[int],
    web_concurrency: str | None,
    count: int,
) -> None:
    monkeypatch.setattr(opal_server_config, "SERVER_WORKER_COUNT", None)
    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    if web_concurrency is not None:
        monkeypatch.setenv("WEB_CONCURRENCY", web_concurrency)

    _run_server()

    assert uvicorn_workers == [count]
