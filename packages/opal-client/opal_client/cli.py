import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import typer

# Add parent path to use local src as package for tests
sys.path.append(str(Path(__file__).parent.parent.absolute()))

from opal_client.config import opal_client_config
from opal_common.authentication.revoked_token_ids import revoked_token_ids_refusal
from opal_common.authentication.startup_check import (
    CLIENT_KEY_SETTINGS,
    auth_settings_refusal,
    public_key_refusal,
)
from opal_common.cli.docs import MainTexts
from opal_common.cli.typer_app import EngineType, get_typer_app
from opal_common.config import opal_common_config
from opal_common.http_utils import redact_sensitive_text

if TYPE_CHECKING:
    from fastapi.applications import FastAPI
    from typer.models import Context

app = get_typer_app()


@app.command()
def run(
    engine_type: EngineType = typer.Option(EngineType.UVICORN, help="What serves the API"),
) -> None:
    """Run the client as a daemon."""
    # Before an engine starts: each of several workers would log the refusal.
    # In the order the client checks them.
    refusal = (
        auth_settings_refusal(CLIENT_KEY_SETTINGS)
        or public_key_refusal()
        or revoked_token_ids_refusal(opal_client_config.AUTH_REVOKED_TOKEN_IDS)
    )
    if refusal is not None:
        # As the log masks it: a check may repeat a setting's value.
        typer.echo(redact_sensitive_text(refusal), err=True)
        raise typer.Exit(1)
    typer.echo(f"-- Starting OPAL client (with {engine_type}) --")
    from opal_common.corn_utils import (  # noqa: PLC0415  # imported only to run the client
        run_gunicorn,
        run_uvicorn,
        uvicorn_worker_count,
    )

    if engine_type == EngineType.GUNICORN:
        app: FastAPI
        from opal_client.main import app  # noqa: PLC0415  # the import creates the client

        run_gunicorn(
            app,
            opal_client_config.CLIENT_API_SERVER_WORKER_COUNT,
            host=opal_client_config.CLIENT_API_SERVER_HOST,
            port=opal_client_config.CLIENT_API_SERVER_PORT,
        )
    else:
        workers = uvicorn_worker_count(opal_client_config.CLIENT_API_SERVER_WORKER_COUNT)
        if workers > 1:
            # uvicorn starts each of them as a new process, which reads its settings from the
            # environment: without the options there, it would run without them.
            opal_client_config.export_options()
            opal_common_config.export_options()
        run_uvicorn(
            "opal_client.main:app",
            workers,
            host=opal_client_config.CLIENT_API_SERVER_HOST,
            port=opal_client_config.CLIENT_API_SERVER_PORT,
        )


@app.command()
def print_config() -> None:
    """To test config values, print the configuration parsed from ENV and CMD."""
    typer.echo("Printing configuration values")
    typer.echo(str(opal_client_config))
    typer.echo(str(opal_common_config))


def cli() -> None:
    """Run the OPAL client's command line, with its settings as options."""
    main_texts = MainTexts("OPAL-CLIENT", "client")

    def on_start(ctx: Context, **_kwargs: Any) -> None:
        if ctx.invoked_subcommand is None or ctx.invoked_subcommand == "run":
            typer.secho(main_texts.header, bold=True, fg=typer.colors.MAGENTA)
        if ctx.invoked_subcommand is None:
            typer.echo(ctx.get_usage())
            typer.echo(main_texts.docs)

    opal_client_config.cli(
        [opal_common_config],
        typer_app=app,
        help=main_texts.docs,
        on_start=on_start,
    )


if __name__ == "__main__":
    cli()
