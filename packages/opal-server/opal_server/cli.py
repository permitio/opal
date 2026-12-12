import os
import sys

import typer
from click.core import Context
from fastapi.applications import FastAPI
from typer.main import Typer

# Add parent path to use local src as package for tests
root_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), os.path.pardir))
sys.path.append(root_dir)

from opal_common.authentication.startup_check import (
    SERVER_KEY_SETTINGS,
    auth_settings_refusal,
    public_key_refusal,
)
from opal_common.cli.docs import MainTexts
from opal_common.cli.typer_app import get_typer_app
from opal_common.config import opal_common_config
from opal_common.corn_utils import run_gunicorn, run_uvicorn
from opal_server.config import opal_server_config
from opal_server.startup_checks import (
    policy_repo_ssh_refusal,
    scopes_settings_refusal,
    webhook_secret_refusal,
)

app = get_typer_app()


@app.command()
def run(engine_type: str = typer.Option("uvicorn", help="uvicorn or gunicorn")):
    """Run the server as a daemon."""
    # Before an engine starts: with several workers, uvicorn starts a worker
    # again each time it stops at startup, so the server's own refusal would not
    # end the command. In the order a worker checks them, so both refuse with
    # the same error first.
    refusal = (
        auth_settings_refusal(SERVER_KEY_SETTINGS)
        or public_key_refusal()
        or scopes_settings_refusal()
        or policy_repo_ssh_refusal(opal_server_config.REPO_WATCHER_ENABLED)
        or webhook_secret_refusal()
    )
    if refusal is not None:
        typer.echo(refusal, err=True)
        raise typer.Exit(1)
    typer.echo(f"-- Starting OPAL Server (with {engine_type}) --")

    if engine_type == "gunicorn":
        app: FastAPI
        from opal_server.main import app

        run_gunicorn(
            app,
            opal_server_config.SERVER_WORKER_COUNT,
            host=opal_server_config.SERVER_HOST,
            port=opal_server_config.SERVER_BIND_PORT,
        )
    else:
        run_uvicorn(
            "opal_server.main:app",
            workers=opal_server_config.SERVER_WORKER_COUNT,
            host=opal_server_config.SERVER_HOST,
            port=opal_server_config.SERVER_BIND_PORT,
        )


@app.command()
def print_config():
    """To test config values, print the configuration parsed from ENV and
    CMD."""
    typer.echo("Printing configuration values")
    typer.echo(str(opal_server_config))
    typer.echo(str(opal_common_config))


def cli():
    main_texts = MainTexts("💎 OPAL-SERVER 💎", "server")

    def on_start(ctx: Context, **kwargs):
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
