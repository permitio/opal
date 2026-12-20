from enum import StrEnum

import typer
from opal_common.cli.commands import all_commands


class EngineType(StrEnum):
    """What ``run`` serves a package's app with: its ``--engine-type``."""

    UVICORN = "uvicorn"
    GUNICORN = "gunicorn"


def get_typer_app() -> typer.Typer:
    """A typer app with the commands every OPAL package's CLI offers."""
    app = typer.Typer()
    for cmd in all_commands:
        app.command()(cmd)
    return app
