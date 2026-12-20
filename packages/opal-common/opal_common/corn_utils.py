"""Utilities to run UVICORN / GUNICORN."""

import inspect
import multiprocessing
import os
import sys
from typing import TYPE_CHECKING, Any, cast, override

import gunicorn.app.base
from opal_common.start_refusal import START_REFUSED_EXIT_CODE

if TYPE_CHECKING:
    from gunicorn.config import Config


def calc_default_number_of_workers() -> int:
    """The default number of workers: two per CPU, and one more."""
    return (multiprocessing.cpu_count() * 2) + 1


class GunicornApp(gunicorn.app.base.BaseApplication):
    """A gunicorn application that serves ``app`` with the given gunicorn settings."""

    def __init__(self, app: object, options: dict[str, object] | None = None) -> None:
        self.options = options or {}
        self.application = app
        super().__init__()

    @override
    def load_config(self) -> None:
        """Set each of the options gunicorn has a setting for and that is not None."""
        # BaseApplication.do_load_config sets cfg before it calls load_config.
        cfg = cast("Config", self.cfg)
        config = {
            key: value
            for key, value in self.options.items()
            if key in cfg.settings and value is not None
        }
        for key, value in config.items():
            cfg.set(key.lower(), value)

    @override
    def load(self) -> object:
        """The application gunicorn serves."""
        return self.application


def run_gunicorn(
    app: object,
    number_of_workers: int | None = None,
    host: str | None = None,
    port: int | None = None,
    **kwargs: Any,
) -> None:
    """Serve ``app`` with gunicorn and uvicorn workers.

    Args:
        app: The ASGI application.
        number_of_workers: The number of workers; by default two per CPU, and one more.
        host: The address to bind to; 127.0.0.1 by default.
        port: The port to bind to; 8080 by default.
        **kwargs: Other gunicorn settings.
    """
    options = {
        "bind": "{}:{}".format(host or "127.0.0.1", port or "8080"),
        "workers": number_of_workers or calc_default_number_of_workers(),
        "worker_class": "uvicorn_worker.UvicornWorker",
    }
    options.update(kwargs)
    GunicornApp(app, options).run()


def uvicorn_worker_count(configured: int | None) -> int:
    """The number of workers uvicorn starts when ``configured`` is the number it is given.

    For None that is ``WEB_CONCURRENCY``, or one worker when it is not set.
    """
    if configured is None:
        configured = int(os.environ.get("WEB_CONCURRENCY", "1"))
    return configured or 1


def run_uvicorn(
    app_path: str,
    number_of_workers: int | None = None,
    host: str | None = None,
    port: int | None = None,
    *,
    reload: bool = False,
    **kwargs: Any,
) -> None:
    """Serve the application at ``app_path`` with uvicorn.

    A start that fails ends the process with uvicorn's exit code for it, 3.
    With several workers, uvicorn before 0.50 starts them again instead, and
    with ``kwargs`` too ``uvicorn.run`` returns.

    Args:
        app_path: The application's import string, ``module:attribute``.
        number_of_workers: The number of workers; by default two per CPU, and one more.
        host: The address to bind to; 127.0.0.1 by default.
        port: The port to bind to; 8080 by default.
        reload: Whether to restart the server when the code changes.
        **kwargs: Other uvicorn settings.
    """
    options: dict[str, Any] = {
        "host": host or "127.0.0.1",
        "port": port or "8080",
        "reload": reload,
        "workers": number_of_workers or calc_default_number_of_workers(),
    }
    options.update(kwargs)
    # uvicorn is not an opal-common requirement: imported only when it serves.
    import uvicorn  # noqa: PLC0415  # optional dependency

    if kwargs or reload or options["workers"] == 1:
        uvicorn.run(app_path, **options)
    else:
        _run_uvicorn_workers(app_path, options)


def _run_uvicorn_workers(app_path: str, options: dict[str, Any]) -> None:
    """Run several uvicorn workers as ``uvicorn.run`` does, but fail when their start does.

    ``uvicorn.run`` returns when a worker that cannot start stops them all, as
    it does when a signal stops them.
    """
    import uvicorn  # noqa: PLC0415  # optional dependency
    from uvicorn.supervisors import Multiprocess  # noqa: PLC0415  # optional dependency

    config = uvicorn.Config(app_path, **options)
    arguments: dict[str, Any] = {"sockets": [config.bind_socket()]}
    if "target" in inspect.signature(Multiprocess).parameters:
        # uvicorn before 0.51
        arguments["target"] = uvicorn.Server(config).run
    supervisor = Multiprocess(config, **arguments)
    supervisor.run()
    if any(worker.process.exitcode == START_REFUSED_EXIT_CODE for worker in supervisor.processes):
        sys.exit(START_REFUSED_EXIT_CODE)
