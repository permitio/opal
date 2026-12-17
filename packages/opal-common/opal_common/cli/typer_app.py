import typer
from opal_common.cli.commands import all_commands


def get_typer_app() -> typer.Typer:
    """A typer app with the commands every OPAL package's CLI offers."""
    app = typer.Typer()
    for cmd in all_commands:
        app.command()(cmd)
    return app
