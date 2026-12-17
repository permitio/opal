from collections.abc import Callable

import click
import typer
from opal_common.confi.types import ConfiEntry
from typer.core import TyperCommand
from typer.main import Typer


def create_click_cli(confi_entries: dict[str, ConfiEntry], callback: Callable):
    cli = callback
    for entry in confi_entries.values():
        option_kwargs = entry.get_cli_option_kwargs()
        # make the key fit cmd-style (i.e. kebab-case)
        adjusted_key = entry.key.lower().replace("_", "-")
        keys = [f"--{adjusted_key}", entry.key]
        # add flag if given (i.e '-t' option)
        if entry.flags is not None:
            keys.extend(entry.flags)
        # use lower case as the key, and as is (no prefix, and no case altering) as the name
        # see https://click.palletsprojects.com/en/7.x/options/#name-your-options
        cli = click.option(*keys, **option_kwargs)(cli)
    # pass context
    cli = click.pass_context(cli)
    # wrap in group
    return click.group(invoke_without_command=True)(cli)


def get_cli_object_for_config_objects(
    config_objects: list,
    typer_app: Typer = None,
    help: str | None = None,
    on_start: Callable | None = None,
):
    # callback to save CLI results back to objects
    def callback(ctx, **kwargs) -> None:
        if callable(on_start):
            on_start(ctx, **kwargs)

        for key, value in kwargs.items():
            # find the confi-object which the key belongs to and ...
            for config_obj in config_objects:
                if key in config_obj.entries:
                    # ... update that object with the new value
                    setattr(config_obj, key, value)
                    config_obj._entries[key].value = value

    if help is not None:
        callback.__doc__ = help
    # Create a merged config-entires map
    entries = {}
    for config_obj in config_objects:
        entries.update(config_obj.entries)
    # convert to a click-cli group
    click_group = create_click_cli(entries, callback)
    # add the typer app into our click group
    if typer_app is not None:
        typer_click_object = typer.main.get_command(typer_app)
        # add the app commands directly to out click app
        for name, cmd in typer_click_object.commands.items():
            click_group.add_command(_run_as_typer_does(cmd), name)
    return click_group


def _run_as_typer_does(command: TyperCommand) -> click.Command:
    """A click command that hands its arguments to a typer command and runs
    it the way typer runs a command on its own.

    typer carries its own copy of click, and a click group does not handle
    the exceptions that copy raises: a typer command's --help, a wrong option
    or an abort would end in a traceback and exit code 1. The command's own
    main() shows the help, the usage error or the abort, and exits with
    click's code for it.
    """

    def run(ctx: click.Context) -> None:
        command.main(args=ctx.args, prog_name=ctx.command_path, standalone_mode=True)

    return click.Command(
        command.name,
        callback=click.pass_context(run),
        help=command.help,
        short_help=command.short_help,
        hidden=command.hidden,
        add_help_option=False,
        context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
    )
