import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import typer

# Add parent path to use local src as package for tests
sys.path.append(str(Path(__file__).parent.parent.absolute()))

from opal_common.cli.docs import MainTexts
from opal_common.cli.typer_app import EngineType, get_typer_app
from opal_common.config import opal_common_config
from opal_common.corn_utils import (
    calc_default_number_of_workers,
    run_gunicorn,
    run_uvicorn,
    uvicorn_worker_count,
)
from opal_common.http_utils import redact_sensitive_text
from opal_server.config import opal_server_config
from opal_server.startup_checks import server_start_refusal

if TYPE_CHECKING:
    from click.core import Context
    from fastapi.applications import FastAPI

app = get_typer_app()


@app.command()
def run(
    engine_type: EngineType = typer.Option(EngineType.UVICORN, help="What serves the API"),
) -> None:
    """Run the server as a daemon."""
    # Before an engine starts: each of several workers would log the refusal.
    refusal = server_start_refusal()
    if refusal is not None:
        # As the log masks it: a check may repeat a setting's value.
        typer.echo(redact_sensitive_text(refusal), err=True)
        raise typer.Exit(1)
    typer.echo(f"-- Starting OPAL Server (with {engine_type}) --")

    count = opal_server_config.SERVER_WORKER_COUNT
    if engine_type == EngineType.GUNICORN:
        workers = count or calc_default_number_of_workers()
    else:
        workers = uvicorn_worker_count(count)
    # The statistics, made with the app, divide the workers they know by it to count the servers.
    os.environ["UVICORN_NUM_WORKERS"] = str(workers)

    if engine_type == EngineType.GUNICORN:
        app: FastAPI
        from opal_server.main import app  # noqa: PLC0415  # the import creates the app

        run_gunicorn(
            app,
            workers,
            host=opal_server_config.SERVER_HOST,
            port=opal_server_config.SERVER_BIND_PORT,
        )
    else:
        if workers > 1:
            # uvicorn starts each of them as a new process, which reads its settings from the
            # environment: without the options there, it would run without them.
            opal_server_config.export_options()
            opal_common_config.export_options()
        run_uvicorn(
            "opal_server.main:app",
            workers,
            host=opal_server_config.SERVER_HOST,
            port=opal_server_config.SERVER_BIND_PORT,
        )


@app.command()
def print_config() -> None:
    """To test config values, print the configuration parsed from ENV and CMD."""
    typer.echo("Printing configuration values")
    typer.echo(str(opal_server_config))
    typer.echo(str(opal_common_config))


def cli() -> None:
    """Run the OPAL server's command line, with its settings as options."""
    main_texts = MainTexts("💎 OPAL-SERVER 💎", "server")

    def on_start(ctx: Context, **_kwargs: Any) -> None:
        if ctx.invoked_subcommand is None or ctx.invoked_subcommand == "run":
            typer.secho(main_texts.header, bold=True, fg=typer.colors.MAGENTA)
        if ctx.invoked_subcommand is None:
            typer.echo(ctx.get_usage())
            typer.echo(main_texts.docs)

    opal_server_config.cli(
        [opal_common_config], typer_app=app, help=main_texts.docs, on_start=on_start
    )


if __name__ == "__main__":
    cli()
